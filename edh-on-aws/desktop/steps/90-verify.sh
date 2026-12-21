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
opt_ok() {
  local found
  found=$(find /opt/isaacsim /opt/isaaclab /opt/pai -xdev \( ! -user root -o -perm -o+w -o -perm /6000 \) ! -type l -print -quit 2>/dev/null)
  [[ -z $found ]] || { echo "not root-owned, writable by others, or setuid: $found"; return 1; }
}
no_eula() { ! grep -rIsqE 'OMNI_KIT_ACCEPT_EULA|PRIVACY_CONSENT' /etc/environment /etc/environment.d /etc/profile.d /etc/pai /etc/bash.bashrc; }
on_path() { as_smoke -- bash -lc "command -v $*"; }
torch_cuda() { as_smoke -- timeout 600 /opt/isaaclab/current/.venv/bin/python -c 'import sys, torch; sys.exit(0 if torch.cuda.is_available() else 1)'; }
cdi_ok() { nvidia-ctk cdi list 2>/dev/null | grep -q 'nvidia.com/gpu=all'; }
listen_ok() { ss -tulpnH | pai_py listen-audit "$run_dir/listeners.json"; }
unchanged() { [[ -z $(find -L /opt/isaaclab/current/ -xdev -newer "$run_dir/smoke.start" -print -quit) ]]; }
gpu_desktop=0
[[ $PAI_ON == desktop ]] && pai_gpu && gpu_desktop=1
if (( gpu_desktop )); then
  check "EDH's GPU driver is at least branch $PIN_DRIVER_MIN_MAJOR" pai_driver_check
  check "kernel guard (the next boot keeps EDH's GPU driver)" pai_kernel_guard
fi
check "no /etc/ld.so.preload" test ! -e /etc/ld.so.preload
check "no licence or privacy consent in system files" no_eula
check "/opt trees root-owned, not writable by others, no setuid files" opt_ok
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
  busy=$(timeout 20 nvidia-smi --query-compute-apps=pid --format=csv,noheader | grep -c . || true)
  free_mib=$(timeout 20 nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits | head -n1 | tr -d ' ')
  (( busy == 0 && free_mib >= 8000 )) || die "the GPU is busy ($busy compute processes, $free_mib MiB free): run the smoke test when the desktop is idle"
  touch "$run_dir/smoke.start"
  smoke() {
    # smoke NAME SECONDS COMMAND...: as pai-smoke in the scope pai-smoke-<run>-NAME, which is stopped afterwards.
    local unit=pai-smoke-$PAI_RUN_ID-$1 seconds=$2 rc=0
    shift 2
    timeout -k 10 "$seconds" systemd-run --scope --quiet --unit="$unit" -p CPUWeight=50 -p IOWeight=50 -- \
      setpriv --reuid="$PAI_SMOKE_USER" --regid="$PAI_SMOKE_USER" --init-groups --no-new-privs --inh-caps=-all -- \
      env -i -C "$smoke_home" PATH=/usr/local/bin:/usr/bin:/bin LC_ALL=C.UTF-8 HOME="$smoke_home" USER="$PAI_SMOKE_USER" \
      OMNI_KIT_ACCEPT_EULA=YES VIRTUAL_ENV=/opt/isaaclab/current/.venv "$@" >>"$run_dir/smoke.log" 2>&1 || rc=$?
    systemctl stop "$unit.scope" >/dev/null 2>&1 || true
    return "$rc"
  }
  say "Smoke test: Isaac Sim headless (up to 20 minutes on a first start)"
  check "Isaac Sim starts headless" smoke sim 1200 /opt/isaacsim/current/python.sh -c \
    'from isaacsim import SimulationApp; app = SimulationApp({"headless": True}); app.close()'
  say "Smoke test: Isaac Lab, a few training iterations of Isaac-Cartpole-Direct-v0"
  check "Isaac Lab trains a few iterations" smoke lab 1500 /opt/isaaclab/current/isaaclab.sh -p \
    /opt/isaaclab/current/scripts/reinforcement_learning/rsl_rl/train.py --task Isaac-Cartpole-Direct-v0 --headless --max_iterations 2
  check "the shared Isaac Lab tree is unchanged" unchanged
fi
pai_py write-json "$PAI_STATE/manifest.json" release="$PAI_RELEASE" setup_rev="$PAI_SETUP_REV" stages="$PAI_EXPECT" \
  driver="$(pai_driver)" kernel="$(uname -r)" run="$PAI_RUN_ID" failed_checks="${failed[*]:-}"
(( ${#failed[@]} == 0 )) || die "verify: ${#failed[@]} check(s) failed: ${failed[*]} (details in $run_dir/verify.log)"
say "verify: all checks passed"
