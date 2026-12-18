# shellcheck shell=bash
# s10-check (add-ons): the setup stages the add-on builds on, EDH's bootstrap, EDH's GPU driver and the kernel
# guard, disk and egress; holds SSM Agent refreshes for the run. Mode=remove needs none of it.
pai_enter
addon=${PAI_DOC#addon-}
if [[ $PAI_MODE == remove ]]; then
  say "Mode remove: no checks needed"
  exit 0
fi
for stage in $PAI_REQUIRES; do
  [[ -n $(pai_py marker-get stages "$stage") ]] \
    || die 69 "the setup's $stage stage is not installed: run pai edh desktop install first; the add-on was not installed"
done
state=$(pai_edh_state)
[[ $state == *'"state":"done"'* ]] || die 75 "EDH's bootstrap has not finished: $(sed -E 's/.*"reason":"([^"]*)".*/\1/' <<<"$state")"
if pai_gpu; then
  pai_driver_check
  pai_kernel_guard || die "$PAI_KG"
fi
free=$(pai_free_gb /)
(( free >= PIN_MIN_FREE_RERUN_GB )) || die "only $free GiB free on /: re-create the desktop with a larger disk (pai edh desktop create ... --disk 200)"
pai_reach "$addon"
if snap list amazon-ssm-agent >/dev/null 2>&1 && snap refresh --hold=6h amazon-ssm-agent >/dev/null 2>&1; then
  pai_py run-set "$PAI_RUN_ID" agent_hold=1
fi
say "Add-on $addon: checks passed"
