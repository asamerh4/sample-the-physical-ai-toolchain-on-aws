# shellcheck shell=bash
# PAI desktop prelude, logging part. Not part of any revision: changing it never re-runs a stage.
#
# One stream per step: standard error joins standard output, and a FIFO feeds a small logger that copies every
# line to SSM (the plugin output and, when the caller asked for it, the PAI CloudWatch log group) and to the
# root-only local step log /var/log/pai-desktop/runs/<run>/<step>.log. On the way it removes terminal escape
# sequences, hides the user part of URLs and Authorization headers, and cuts lines at 8,000 characters. A FIFO,
# not process substitution, so the logger sees the end of the stream and the step ends on time. No background
# process may keep the step's output open: the heartbeat starts with its descriptors on /dev/null.
pai_log_start() {
  local dir=$PAI_LOGS/runs/$PAI_RUN_ID fifo
  install -d -m 0700 "$dir"
  PAI_STEP_LOG=$dir/$PAI_STEP.log
  : >>"$PAI_STEP_LOG"
  chmod 0600 "$PAI_STEP_LOG"
  fifo=$PAI_RUNDIR/log.$$.fifo
  rm -f "$fifo"
  mkfifo -m 0600 "$fifo"
  sed -u -E -e $'s#\x1b\\[[0-9;?]*[ -/]*[@-~]##g' -e 's#(://)[^/@[:space:]]+@#\1***@#g' \
    -e 's#([Aa]uthorization:).*#\1 ***#' -e 's/^(.{8000}).+$/\1 [cut]/' \
    <"$fifo" 2>/dev/null | tee -a "$PAI_STEP_LOG" 2>/dev/null &
  PAI_LOGGER_PID=$!
  exec >"$fifo" 2>&1
  rm -f "$fifo"
}
pai_log_stop() {
  # Close the stream and give the logger up to 10 seconds to drain; then stop it, so SSM's pipe closes.
  local i
  exec >&- 2>&-
  for i in $(seq 1 50); do
    kill -0 "$PAI_LOGGER_PID" 2>/dev/null || return 0
    sleep 0.2
  done
  kill "$PAI_LOGGER_PID" 2>/dev/null || true
}
pai_progress() {
  # pai_progress DONE TOTAL UNIT TEXT: one line the CLI renders as a progress bar.
  printf 'PAI-PROGRESS %s %s/%s %s %s\n' "${PAI_STAGE:-$PAI_STEP}" "$1" "$2" "$3" "${4:-}"
}
