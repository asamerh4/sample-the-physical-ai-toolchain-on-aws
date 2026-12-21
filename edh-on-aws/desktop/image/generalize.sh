# shellcheck shell=bash
# image-generalize (PAI maintainers only; a PAI image builder or a desktop of the image-bake project): removes the
# per-instance and per-owner state before an image is captured, and keeps the installed software in /opt with its
# done markers and the X boot unit, so desktops from the image skip finished stages. Refuses while a PAI job runs or
# waits, on a bake desktop unless image-prepare prepared this machine, and when an Isaac tree is not root's (an image
# is for other people). Never deletes SSM Agent's state (this
# command is still running). On a bake desktop it also removes what identifies the builder: DCV's key pair, the
# directory join (EDH joins every new desktop again), EDH's bootstrap marker of this instance, the SSH host keys and
# the random seed, then cleans cloud-init. The last line is PAI-IMAGE-MANIFEST with what the image holds (no user
# name, no cluster id).
die() {
  local rc=1
  if [[ ${1:-} =~ ^[0-9]+$ ]]; then rc=$1; shift; fi
  python3 -I -c 'import json, sys; print(json.dumps({"pai": "desktop-generalize", "result": "refused", "reason": sys.argv[1], "rc": int(sys.argv[2])}))' "$*" "$rc"
  exit "$rc"
}
pai_run_init
pai_params
pai_target
pai_release_floor
pai_py busy && die 73 "a PAI job is running or waiting here: generalize after it ends"
prepared=$PAI_STATE/image-prepared.json
if [[ $PAI_ON == desktop ]]; then
  [[ -f $prepared && ! -L $prepared ]] || die 69 "image-prepare did not prepare this desktop: a bake runs image-prepare, then setup, then image-generalize"
  [[ $(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1])).get("instance", ""))' "$prepared" 2>/dev/null) == "$PAI_IID" ]] \
    || die 69 "the image-prepare record belongs to another instance: prepare this builder again"
fi
# An image is for other people, so its Isaac trees must be root's. A desktop that image-prepare prepared keeps them
# root-owned (s70-owner-trees hands them only to the owner of an ordinary desktop); trees that someone else owns may
# hold that person's changes, so this refuses them instead of fixing the ownership. Nothing has been removed yet.
for opt in /opt/isaacsim /opt/isaaclab; do
  [[ -d $opt ]] || continue
  other=$(find "$opt" -xdev ! -user root ! -type l -print -quit)
  [[ -z $other ]] || die 69 "$other is not root's: an image needs root-owned Isaac trees; bake on a desktop that image-prepare prepared before its setup ran, or on a PAI image builder"
done
manifest=$(python3 -I -c '
import json, os, re, sys
state, prepared, release, setup_rev, sim, lab, lab_commit, minimum = sys.argv[1:9]
def load(path):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}
folder = os.path.join(state, "stages")
stages = {}
for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
    if re.match(r"^[a-z0-9-]{2,40}[.]json$", name):
        stages[name[:-5]] = str(load(os.path.join(folder, name)).get("rev") or "")
try:
    with open("/etc/os-release") as handle:
        ubuntu = (re.findall(r"^VERSION_ID=\"?([0-9.]+)", handle.read(), re.M) or [None])[0]
except OSError:
    ubuntu = None
builder = load(prepared)
print(json.dumps({"release": int(release or 0), "setup_revision": setup_rev or None, "stages": stages,
                  "isaac_sim": {"version": sim or None}, "isaac_lab": {"version": lab or None, "commit": lab_commit or None},
                  "nvidia": {"driver_version": builder.get("driver") or None, "minimum_major": int(minimum or 0) or None,
                             "source": "edh-bootstrap"},
                  "os": {"ubuntu": ubuntu, "kernel": os.uname().release},
                  "edh": {"version": builder.get("edh_version") or None}}, sort_keys=True))
' "$PAI_STATE" "$prepared" "$PAI_RELEASE" "$PAI_SETUP_REV" "$PIN_ISAAC_SIM_VERSION" "$PIN_ISAAC_LAB_VERSION" \
  "$PIN_ISAAC_LAB_COMMIT" "$PIN_DRIVER_MIN_MAJOR" 2>/dev/null) || manifest='{}'
removed=()
gone() {
  local p
  for p in "$@"; do
    if [[ -e $p || -L $p ]]; then rm -rf --one-file-system "$p"; removed+=("$p"); fi
  done
}
# The owner's subordinate IDs, every local cache (rootless container storage included) and the owner's add-on files.
if [[ -n $PAI_OWNER ]]; then
  sed -i "/^${PAI_OWNER//./\\.}:/d" /etc/subuid /etc/subgid
  loginctl disable-linger "$PAI_OWNER" >/dev/null 2>&1 || true
fi
gone "$PAI_CACHE"/* /etc/pai/docker /etc/systemd/user/pai-docker-rootless.service \
  /etc/systemd/user/default.target.wants/pai-docker-rootless.service /etc/profile.d/z60-pai-docker.sh
# PAI's run state, logs and per-machine records. The done markers of the stages stay; the owner-bound add-ons go.
# Images never carry downloads (archives, keys, packages); the installer's empty downloads folder stays for the
# stages that run on desktops from the image.
gone "$PAI_STATE/runs" "$PAI_STATE/queue" "$PAI_STATE/lease.json" "$PAI_STATE/tmp" "$PAI_STATE/reboots" \
  "$PAI_STATE/release-hwm" "$PAI_STATE/addons/docker.json" "$PAI_STATE/addons/isaaclab-image.json" "$PAI_RUNDIR" \
  "$PAI_LOGS" "$PAI_PUBLIC/status.json" "$PAI_INSTALLER_HOME"/downloads/*
# No cluster settings in an image; no CDI spec (the toolkit writes it at boot); no X configuration of these GPUs
# (the X boot unit writes one for each new desktop's GPUs; /etc/X11/xorg.conf.d stays).
gone /etc/pai/config.json /etc/pai/edh-ca.pem /var/run/cdi/*.yaml /etc/cdi/*.yaml /etc/X11/xorg.conf \
  /etc/X11/xorg.conf.backup /etc/X11/xorg.conf.nvidia-xconfig-original "$prepared"
if [[ $PAI_ON == desktop ]]; then
  # What identifies this builder: DCV's key pair, the directory join (EDH joins every new desktop again), EDH's
  # bootstrap marker of this instance, the SSH host keys and the random seed.
  gone /etc/dcv/dcv.pem /etc/dcv/dcv.key /etc/krb5.keytab /etc/sssd/sssd.conf /var/lib/sss/db/* /var/lib/sss/mc/* \
    "/root/edh_bootstrap_$PAI_IID" /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub /var/lib/systemd/random-seed
  if command -v cloud-init >/dev/null; then cloud-init clean --logs >/dev/null 2>&1 || warn "cloud-init clean failed"; fi
fi
# The machine id is emptied, not deleted, so systemd creates a new one at the first boot.
: >/etc/machine-id
python3 -I -c 'import json, sys; print(json.dumps({"pai": "desktop-generalize", "result": "ok", "on": sys.argv[1], "removed": sys.argv[2:]}))' \
  "$PAI_ON" ${removed[@]+"${removed[@]}"}
printf 'PAI-IMAGE-MANIFEST %s\n' "$manifest"
