#!/usr/bin/env bash
# The newcomer journey: what a new ML developer does on a fresh computer to train through EDH with only an EDH
# sign-in, step by step. Runs on any Linux or macOS machine with bash, git and Python 3.10 or later; run.sh runs it on a
# throwaway EC2 "laptop" as an ordinary user. Prints one line per step:
#   JOURNEY <step> <ok|failed|skipped> <seconds>s <note>
# and, for a failed step, the last lines of its output. Exits 1 when a required step failed.
#
# Inputs (environment):
#   PAI_REPO_URL, PAI_REF        the repository to clone and its branch or tag (the PR's fork and branch, or upstream)
#   EDH_ENDPOINT, EDH_CLUSTER_ID the portal URL (https://host) and the cluster id
#   EDH_USER                     your EDH user name
#   EDH_TLS_PIN                  the portal certificate's SHA-256, while EDH uses its self-signed certificate
#   EDH_PROJECT                  your EDH desktop project, when it is not pai (the one-time setup creates pai)
#   EDH_TOKEN_FILE               a file with your EDH token (created on the portal, My API Tokens); read once, removed
#   LIVE=1                       also run gpu-check for real (about 10-15 minutes and about $1 of GPU time)
#   WORK                         working folder (default ~/pai-newcomer)
# AWS credentials are switched off for the CLI (as for an engineer with only an EDH sign-in).
set -uo pipefail
WORK=${WORK:-$HOME/pai-newcomer}
mkdir -p "$WORK/logs"
export AWS_EC2_METADATA_DISABLED=true AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
unset AWS_PROFILE AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
failed=0

step() {
  # step NAME required|optional COMMAND...: run, time and report one step; its full output goes to $WORK/logs/NAME.log.
  local name=$1 kind=$2 t0=$SECONDS rc=0
  shift 2
  "$@" >"$WORK/logs/$name.log" 2>&1 || rc=$?
  local took=$((SECONDS - t0))
  if (( rc == 0 )); then
    echo "JOURNEY $name ok ${took}s"
  else
    echo "JOURNEY $name failed ${took}s exit $rc"
    # Every FAIL line (pai edh doctor) with its fix line, then the end of the output.
    grep -E -A1 '^[[:space:]]*\[FAIL\]' "$WORK/logs/$name.log" | grep -v '^--$' | sed 's/^/    | /'
    tail -n 6 "$WORK/logs/$name.log" | sed 's/^/    | /'
    [[ $kind == required ]] && failed=1
  fi
  return "$rc"
}
skip() { echo "JOURNEY $1 skipped 0s $2"; }

pai() { "$WORK/venv/bin/pai" "$@"; }

have_tools() {
  command -v git && python3 -c 'import sys; assert sys.version_info >= (3, 10), sys.version' && python3 -m venv --help >/dev/null
}
clone() { rm -rf "$WORK/repo" && GIT_LFS_SKIP_SMUDGE=1 git clone --quiet --depth 1 --branch "$PAI_REF" "$PAI_REPO_URL" "$WORK/repo"; }
install() { rm -rf "$WORK/venv" && python3 -m venv "$WORK/venv" && "$WORK/venv/bin/pip" install --quiet -e "$WORK/repo"; }
login() {
  local pin=()
  [[ -n ${EDH_TLS_PIN:-} ]] && pin=(--tls-pin "$EDH_TLS_PIN")
  pai edh login --user "$EDH_USER" --endpoint "$EDH_ENDPOINT" --cluster-id "$EDH_CLUSTER_ID" "${pin[@]}" \
    --store file --token-stdin <"$EDH_TOKEN_FILE"
  local rc=$?
  rm -f "$EDH_TOKEN_FILE"
  return "$rc"
}
catalog_ready() { pai edh catalog && pai edh catalog | grep -Eq '^gpu-check +check +ready'; }
team_entry() {
  # The team-entry walkthrough of docs/catalog-onboarding.md, verbatim: an overlay with a UR10 reach entry.
  local dir=$WORK/team-catalog
  rm -rf "$dir" && mkdir -p "$dir/entries"
  printf '%s\n' 'apiVersion: pai.edh/job-catalog-v1' 'kind: Overlay' 'disable: []' 'images: {}' 'scopes: {}' \
    >"$dir/overlay.yaml"
  cat >"$dir/entries/isaac-lab-ppo-ur10-reach.yaml" <<'EOF'
# A team entry: the built-in Isaac Lab PPO entry with the UR10 arm reach task as its default.
apiVersion: pai.edh/job-catalog-v1
kind: Workload
id: isaac-lab-ppo-ur10-reach
extends: isaac-lab-ppo
version: 1
title: Isaac Lab PPO on the UR10 arm (reach), 1 GPU
summary: Thousands of UR10 arms learn to reach target poses with PPO in Isaac Lab.
maturity: experimental
maturity_note: A team overlay entry.
enabled_by_default: true
settings:
  task: {default: Isaac-Reach-UR10-v0}
  max_iterations: {default: 1000}
EOF
  (cd "$WORK/repo" && pai edh catalog validate --overlay "$dir" &&
    pai edh catalog compile --overlay "$dir" --out "$dir/catalog.lock.json")
}
team_run() { PAI_EDH_CATALOG_LOCK=$WORK/team-catalog/catalog.lock.json pai edh run isaac-lab-ppo-ur10-reach --dry-run; }
live_run() {
  pai edh run gpu-check --yes --watch | tee "$WORK/live-run.txt"
  local rc=${PIPESTATUS[0]}
  grep -oE 'gpu-check-[0-9]{6}-[0-9]{6}-[0-9a-f]{4}' "$WORK/live-run.txt" | head -1 >"$WORK/run-id"
  return "$rc"
}
runs_show() { pai edh runs list && pai edh runs show "$(cat "$WORK/run-id")"; }

step tools required have_tools || { echo "JOURNEY result failed: install git and Python 3.10+ with venv first"; exit 1; }
step clone required clone || exit 1
step install required install || exit 1
step login required login || exit 1
step whoami required pai edh whoami
if [[ -n ${EDH_PROJECT:-} && ${EDH_PROJECT} != pai ]]; then
  step project required bash -c "cd \"$WORK/repo\" && \"$WORK/venv/bin/pai\" config set edh.project \"$EDH_PROJECT\""
fi
step doctor optional pai edh doctor
step tree required pai edh tree
step catalog required catalog_ready
step dry-run required pai edh run gpu-check --dry-run
step team-entry required team_entry
step team-dry-run required team_run
if [[ ${LIVE:-0} == 1 ]]; then
  step live-run required live_run && step runs-show required runs_show
else
  skip live-run "set LIVE=1 to submit gpu-check for real"
fi
if (( failed )); then echo "JOURNEY result failed"; exit 1; fi
echo "JOURNEY result ok"
