# shellcheck shell=bash
# s90-verify (always): checks what the stages installed, without changing it. With Smoke=yes (and AcceptEula=yes)
# also Isaac Sim headless and a few Isaac Lab training iterations, as the system account pai-smoke (never as the
# desktop owner), in its own systemd scope, refused while the GPU is busy. Writes /var/lib/pai-desktop/manifest.json.
pai_enter
run_dir=$PAI_STATE/runs/$PAI_RUN_ID.d
smoke_home=/var/lib/pai-smoke
failed=()
check() {
  # check WHAT COMMAND...: one line per check; failures are collected and listed at the end.
  local what=$1
  shift
  if ( "$@" ) >>"$run_dir/verify.log" 2>&1; then say "ok: $what"; else say "FAILED: $what"; failed+=("$what"); fi
}
installed() { [[ -n $(pai_py marker-get stages "$1") ]]; }
as_smoke() { pai_as "$PAI_SMOKE_USER" "$smoke_home" "$@"; }
# The current Isaac Sim and Isaac Lab trees are the desktop owner's (s70-owner-trees), and root's on an image builder
# and on a desktop prepared for a bake; /opt/pai, the folders /opt/isaacsim and /opt/isaaclab and their current links
# are root's. The owner is compared by UID, so a name that does not resolve cannot make the check pass.
tree_uid=0 tree_owner=root
if [[ $PAI_ON == desktop && ! -f $PAI_STATE/image-prepared.json ]]; then
  pai_owner_ids
  tree_uid=$PAI_UID tree_owner=$PAI_OWNER
fi
opt_ok() {
  local found link p
  found=$(find /opt/isaacsim /opt/isaaclab /opt/pai -xdev \( -perm -o+w -o -perm /6000 \) ! -type l -print -quit 2>/dev/null)
  [[ -z $found ]] || { echo "writable by others, or setuid: $found"; return 1; }
  found=$(find /opt/pai -xdev ! -user root ! -type l -print -quit 2>/dev/null)
  [[ -z $found ]] || { echo "not root-owned: $found"; return 1; }
  for p in /opt/isaacsim /opt/isaaclab /opt/isaacsim/current /opt/isaaclab/current; do
    [[ ! -e $p && ! -L $p ]] || [[ $(stat -c %U "$p") == root ]] || { echo "not root-owned: $p"; return 1; }
  done
  for link in /opt/isaacsim/current /opt/isaaclab/current; do
    [[ -L $link ]] || continue
    found=$(find "$(readlink -f "$link")" -xdev ! -uid "$tree_uid" ! -type l -print -quit) || { echo "cannot check $link"; return 1; }
    [[ -z $found ]] || { echo "not owned by $tree_owner: $found"; return 1; }
  done
}
no_eula() { ! grep -rIsqE 'OMNI_KIT_ACCEPT_EULA|PRIVACY_CONSENT' /etc/environment /etc/environment.d /etc/profile.d /etc/pai /etc/bash.bashrc; }
on_path() { as_smoke -- bash -lc "command -v $*"; }
torch_cuda() { as_smoke -- timeout 600 /opt/isaaclab/current/.venv/bin/python -c 'import sys, torch; sys.exit(0 if torch.cuda.is_available() else 1)'; }
cdi_ok() { nvidia-ctk cdi list 2>/dev/null | grep -q 'nvidia.com/gpu=all'; }
listen_ok() { ss -tulpnH | pai_py listen-audit "$run_dir/listeners.json"; }
# The smoke account may read the trees and write nothing into them (it cannot: they are not writable by others).
smoke_clean() { [[ -z $(find /opt/isaaclab/current/ /opt/isaacsim/current/ -xdev -user "$PAI_SMOKE_USER" -print -quit) ]]; }
gpu_desktop=0
[[ $PAI_ON == desktop ]] && pai_gpu && gpu_desktop=1
if (( gpu_desktop )); then
  check "EDH's GPU driver is at least branch $PIN_DRIVER_MIN_MAJOR" pai_driver_check
  check "kernel guard (the next boot keeps EDH's GPU driver)" pai_kernel_guard
fi
check "no /etc/ld.so.preload" test ! -e /etc/ld.so.preload
check "no licence or privacy consent in system files" no_eula
check "/opt: Isaac trees owned by $tree_owner, the rest by root; none writable by others or setuid" opt_ok
commands=''
installed isaacsim && commands+=' isaacsim'
installed isaaclab && commands+=' isaaclab isaaclab-python'
installed pai && commands+=' pai'
[[ -z $commands ]] || check "on a login shell's PATH:$commands" on_path "$commands"
if installed pai; then
  check "pai --version" as_smoke -- /usr/local/bin/pai --version
  check "module avail pai" as_smoke -- bash -lc 'module -t avail pai 2>&1 | grep -q pai'
fi
if (( gpu_desktop )) && installed isaaclab; then
  check "Isaac Lab's Python imports torch with CUDA" torch_cuda
fi
if installed isaaclab; then
  check "the isaaclab launcher runs Isaac Lab's Python" as_smoke -- bash -lc 'isaaclab-python -c "import isaaclab"'
fi
if (( gpu_desktop )) && installed containers; then
  check "CDI lists nvidia.com/gpu=all" cdi_ok
fi
say "APT::Periodic: $(apt-config dump APT::Periodic 2>/dev/null | tr '\n' ' ' || true)"
held=$(pai_held)
[[ -z $held ]] || warn "kernel metas installed but not held: $held"
check "no new listener of PAI outside loopback" listen_ok
check "EDH's GL and X files unchanged" pai_py gl-compare "$run_dir/gl.json"
smoke='' eula=''
pai_param Smoke smoke
if [[ $smoke == yes ]]; then
  pai_param AcceptEula eula
  [[ $eula == yes && $gpu_desktop == 1 ]] || die "the smoke test needs AcceptEula=yes and an NVIDIA GPU desktop"
  installed isaaclab || die "the smoke test needs the isaacsim and isaaclab stages"
  # EDH's DCV agent encodes the session on the GPU (a compute process while someone is connected): it does not count.
  busy=$(timeout 20 nvidia-smi --query-compute-apps=process_name --format=csv,noheader | grep -vc dcvagent || true)
  free_mib=$(timeout 20 nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits | head -n1 | tr -d ' ')
  (( busy == 0 && free_mib >= 8000 )) || die "GPU busy ($busy compute processes besides DCV, $free_mib MiB free): retry when idle"
  smoke() {
    # smoke NAME SECONDS COMMAND...: as pai-smoke in the scope pai-smoke-<run>-NAME, which is stopped afterwards.
    # TMPDIR is its own home: Isaac Lab downloads assets below tempfile.gettempdir(), and in the shared temporary
    # folder those download folders belong to whoever downloaded first, so one account would fail on the other's.
    local unit=pai-smoke-$PAI_RUN_ID-$1 seconds=$2 rc=0
    shift 2
    timeout -k 10 "$seconds" systemd-run --scope --quiet --unit="$unit" -p CPUWeight=50 -p IOWeight=50 -- \
      setpriv --reuid="$PAI_SMOKE_USER" --regid="$PAI_SMOKE_USER" --init-groups --no-new-privs --inh-caps=-all -- \
      env -i -C "$smoke_home" PATH=/usr/local/bin:/usr/bin:/bin LC_ALL=C.UTF-8 HOME="$smoke_home" TMPDIR="$smoke_home" USER="$PAI_SMOKE_USER" \
      OMNI_KIT_ACCEPT_EULA=YES VIRTUAL_ENV=/opt/isaaclab/current/.venv "$@" >>"$run_dir/smoke.log" 2>&1 || rc=$?
    systemctl stop "$unit.scope" >/dev/null 2>&1 || true
    return "$rc"
  }
  say "Smoke test: Isaac Sim headless (up to 20 min on a first start)"
  check "Isaac Sim starts headless" smoke sim 1200 /opt/isaacsim/current/python.sh -c \
    'from isaacsim import SimulationApp; app = SimulationApp({"headless": True}); app.close()'
  # Isaac Lab 3.0's own layout: one train.py with --rl_library, task ids without -v0, and no viewer unless
  # --visualizer asks for one.
  say "Smoke test: Isaac Lab trains Isaac-Cartpole-Direct"
  check "Isaac Lab trains a few iterations" smoke lab 1500 /opt/isaaclab/current/.venv/bin/isaaclab -p \
    /opt/isaaclab/current/scripts/reinforcement_learning/train.py --rl_library rsl_rl --task Isaac-Cartpole-Direct --max_iterations 2
  check "pai-smoke wrote nothing into the Isaac trees" smoke_clean
fi
pai_py write-json "$PAI_STATE/manifest.json" release="$PAI_RELEASE" setup_rev="$PAI_SETUP_REV" stages="$PAI_EXPECT" \
  driver="$(pai_driver)" kernel="$(uname -r)" run="$PAI_RUN_ID" failed_checks="${failed[*]:-}"
(( ${#failed[@]} == 0 )) || die "verify: ${#failed[@]} check(s) failed: ${failed[*]} (details in $run_dir/verify.log)"
say "verify: all checks passed"
