# shellcheck shell=bash
# status (op, read-only, no lease, 60 seconds): exactly one JSON line (pai.desktop.status/1, at most 8 KB): EDH's
# bootstrap, EDH's GPU driver and the kernel guard, disk, each stage and add-on against the revisions this release
# expects (so "stale" shows an available update), the PAI job lease, the queue and the last run. Every probe has a
# time limit. A refused target or a retired document version gives one JSON line with the reason and changes nothing.
die() {
  local rc=1
  if [[ ${1:-} =~ ^[0-9]+$ ]]; then rc=$1; shift; fi
  python3 -I -c 'import json, sys; print(json.dumps({"schema": "pai.desktop.status/1", "error": sys.argv[1], "rc": int(sys.argv[2])}))' "$*" "$rc"
  exit "$rc"
}
PAI_MODE=install
pai_params
pai_target
pai_release_floor ro
gpu=0 driver='' kguard=ok held='' cache=''
if pai_gpu; then
  gpu=1
  driver=$(timeout -k 1 5 nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n1 | tr -d ' ' || true)
  pai_kernel_guard || kguard=$PAI_KG
  held=$(pai_held)
fi
if [[ $PAI_ON == desktop ]]; then
  edh=$(timeout -k 1 25 python3 -I -c "$PAI_PY_SRC" edh-state "$PAI_IID" "$SITE_CLUSTER_ID" "$gpu" "$PIN_EDH_TESTED_VERSION" || true)
  cache=$(timeout -k 1 5 du -s -BG "$PAI_CACHE/$PAI_OWNER" 2>/dev/null | cut -f1 | tr -d G || true)
fi
uu=$(timeout -k 1 5 apt-config dump APT::Periodic::Unattended-Upgrade 2>/dev/null | sed -n 's/.*"\(.*\)";/\1/p' || true)
env S_IID="$PAI_IID" S_ON="$PAI_ON" S_CLUSTER="$SITE_CLUSTER_ID" S_OWNER="$PAI_OWNER" S_EDH="${edh:-}" S_GPU="$gpu" \
  S_DRIVER="$driver" S_MIN="$PIN_DRIVER_MIN_MAJOR" S_TESTED="$PIN_DRIVER_TESTED_BRANCH" S_KRUN="$(uname -r)" \
  S_KNEW="$(pai_newest_kernel)" S_KGUARD="$kguard" S_HELD="${held:-all held}" S_UU="$uu" S_FREE="$(pai_free_gb /)" \
  S_CACHE="$cache" PAI_EXPECT="$PAI_EXPECT" PAI_EXPECT_ADDONS="$PAI_EXPECT_ADDONS" PAI_SETUP_REV="$PAI_SETUP_REV" \
  PAI_RELEASE="$PAI_RELEASE" python3 -I -c "$PAI_PY_SRC" status 0
