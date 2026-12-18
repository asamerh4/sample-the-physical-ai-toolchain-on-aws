# shellcheck shell=bash
# logs (op, read-only, 30 seconds): one JSON header line, then the tail of one step's local log (at most 20,000
# characters, terminal escape sequences removed). The fallback when CloudWatch output is missing or the caller may
# not read the PAI log group.
die() {
  local rc=1
  if [[ ${1:-} =~ ^[0-9]+$ ]]; then rc=$1; shift; fi
  python3 -I -c 'import json, sys; print(json.dumps({"found": False, "error": sys.argv[1], "rc": int(sys.argv[2])}))' "$*" "$rc"
  exit "$rc"
}
PAI_MODE=install
pai_params
pai_target
pai_release_floor ro
step='' run='' lines=''
pai_param Step step
pai_param RunId run
pai_param Lines lines
pai_py logs "$step" "$run" "$lines"
