# shellcheck shell=bash
# cancel (op, 60 seconds): stops one PAI job. A waiting job sees its cancel flag and exits 143; a running one gets
# its cancel flag, then TERM for the step's descendants (deepest first) and the step, and KILL after 10 seconds;
# the later steps of that run see the flag and stop at once. Services that systemd started are never touched.
# Prints one JSON line: {"cancelled", "run", "state": "running|queued|none", "detail"}.
die() {
  local rc=1
  if [[ ${1:-} =~ ^[0-9]+$ ]]; then rc=$1; shift; fi
  python3 -I -c 'import json, sys; print(json.dumps({"cancelled": False, "run": "", "state": "none", "detail": sys.argv[1], "rc": int(sys.argv[2])}))' "$*" "$rc"
  exit "$rc"
}
PAI_MODE=install
pai_params
pai_target
pai_release_floor ro
which=''
pai_param RunId which
pai_py cancel "$which"
