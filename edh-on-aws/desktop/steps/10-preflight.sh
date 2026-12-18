# shellcheck shell=bash
# s10-preflight (always, read-mostly): waits for EDH's bootstrap, checks EDH's GPU driver and the kernel guard,
# disk, mounts and egress, holds SSM Agent refreshes for the run, and records the baselines verify compares with.
pai_enter
run_dir=$PAI_STATE/runs/$PAI_RUN_ID.d
install -d -m 0700 "$run_dir"
if [[ $PAI_ON == desktop ]]; then
  # All signals of EDH's bootstrap must hold on two polls at least 60 seconds apart (lib/core.py edh-state).
  deadline=$((SECONDS + 2700)) since='' last=''
  while :; do
    state=$(pai_edh_state)
    reason=$(sed -E 's/.*"reason":"([^"]*)".*/\1/' <<<"$state")
    if [[ $state == *'"state":"done"'* ]]; then
      [[ -n $since ]] || since=$SECONDS
      (( SECONDS - since >= 60 )) && break
    else
      since=''
      [[ $reason == "$last" ]] || say "Waiting for EDH's bootstrap: $reason"
      last=$reason
    fi
    (( SECONDS < deadline )) || die 75 "EDH's bootstrap did not finish within 45 minutes: $reason. See /root/edh_bootstrap_$PAI_IID/logs and EDH's bootstrap log folder, then run the install again"
    sleep 20
  done
  version=$(sed -E 's/.*"version":"([^"]*)".*/\1/' <<<"$state")
  say "EDH's bootstrap: finished (EDH ${version:-unknown})"
  [[ $version == "$PIN_EDH_TESTED_VERSION" ]] || warn "EDH ${version:-unknown} is not the release PAI was tested with ($PIN_EDH_TESTED_VERSION)"
  if pai_gpu; then
    pai_driver_check
    pai_kernel_guard || die "$PAI_KG"
    held=$(pai_held)
    [[ -z $held ]] || warn "kernel metas installed but not held: $held(EDH holds them on NVIDIA desktops; PAI never changes the kernel)"
  else
    say "No NVIDIA GPU: only the base and pai stages run on this desktop."
  fi
else
  # A PAI image builder (Mode=bake): no EDH bootstrap and no driver; PAI never changes its kernel either.
  [[ $(pai_newest_kernel) == "$(uname -r)" ]] || die "the newest installed kernel is not the running one, so an image of this builder would boot another kernel: start again from a fresh builder"
  say "PAI image builder: no EDH bootstrap and no GPU driver checks"
fi
say "Unattended upgrades: $(apt-config dump APT::Periodic::Unattended-Upgrade 2>/dev/null | tr -d '\n' || true)"
free=$(pai_free_gb /)
need=$PIN_MIN_FREE_FIRST_GB
[[ -n $(pai_py marker-get stages base) ]] && need=$PIN_MIN_FREE_RERUN_GB
(( free >= need )) || die "only $free GiB free on /, this run needs $need GiB: re-create the desktop with a larger disk (pai edh desktop create ... --disk 200)"
say "Free disk on /: $free GiB"
for mount in /data /apps; do
  if timeout 5 mountpoint -q "$mount"; then say "$mount: mounted"; else say "$mount: not mounted (PAI writes nothing there)"; fi
done
for stage in $PAI_STAGES_ALL; do
  pai_selected "$stage" || continue
  [[ $PAI_ON == builder || $stage == base || $stage == pai ]] || pai_gpu || continue
  pai_reach "$stage"
done
curl --proto '=https' --tlsv1.2 -sS -o /dev/null --max-time 5 "https://logs.$PAI_REGION.$PAI_DOMAIN/" 2>/dev/null \
  || warn "CloudWatch Logs (logs.$PAI_REGION.$PAI_DOMAIN) is not reachable: live logs need it; the run continues"
if snap list amazon-ssm-agent >/dev/null 2>&1 && snap refresh --hold=6h amazon-ssm-agent >/dev/null 2>&1; then
  pai_py run-set "$PAI_RUN_ID" agent_hold=1
  say "SSM Agent refreshes are held during this run"
fi
ss -tulpnH 2>/dev/null | pai_py listen-save "$run_dir/listeners.json"
pai_py gl-save "$run_dir/gl.json"
say "Baselines recorded: listeners and EDH's GL and X files"
