# shellcheck shell=bash
# s99-finish (finallyStep: also after a failed step). Releases what this run holds (the lease, the SSM Agent
# refresh hold), removes the service-start guard once no PAI job runs or waits, prunes old runs, refreshes the
# public status snapshot and prints one summary JSON line. It always exits 0: SSM's command status already shows a
# failure. Where s00-prepare did not verify the target for this command, it changes nothing. It never removes the
# guard's token: only the step that set it does (another job may be installing packages right now), and a token
# whose step has ended is inert.
pai_run_init
if ! pai_py run-verified "$PAI_RUN_ID" "$PAI_COMMAND_ID"; then
  printf '{"pai":"desktop-finish","doc":"%s","run":"%s","result":"refused","reason":"the target checks did not pass; nothing was changed"}\n' "$PAI_DOC" "$PAI_RUN_ID"
  exit 0
fi
pai_enter
pai_py lease-release "$PAI_RUN_ID" "$PAI_DOC" "$PAI_COMMAND_ID" || true
if [[ $(pai_py run-get "$PAI_RUN_ID" agent_hold) == 1 ]]; then
  snap refresh --unhold amazon-ssm-agent >/dev/null 2>&1 || true
fi
if [[ -f /usr/sbin/policy-rc.d ]] && grep -q '^#PAI-QUIET' /usr/sbin/policy-rc.d && ! pai_py busy; then
  rm -f /usr/sbin/policy-rc.d
fi
pai_py prune 20 "$PAI_LIB_REV" "$PAI_BLOCK_REV" || true
summary=$(pai_py summary "$PAI_RUN_ID" "$PAI_STAGES_ALL" || true)
env S_IID="$PAI_IID" S_ON="$PAI_ON" S_CLUSTER="$SITE_CLUSTER_ID" S_OWNER="$PAI_OWNER" PAI_EXPECT="$PAI_EXPECT" \
  PAI_EXPECT_ADDONS="$PAI_EXPECT_ADDONS" PAI_SETUP_REV="$PAI_SETUP_REV" PAI_RELEASE="$PAI_RELEASE" \
  python3 -I -c "$PAI_PY_SRC" status 1 >/dev/null 2>&1 || true
[[ -n $summary ]] || summary='{"pai":"desktop-finish","result":"unknown"}'
PAI_SUMMARY=$summary
exit 0
