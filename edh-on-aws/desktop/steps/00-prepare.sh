# shellcheck shell=bash
# s00-prepare (setup, add-ons, image-prepare). Order: parameters (exit 64) and the target (exit 65) before any
# write; then the release floor (65 retired, 75 unreadable), so that a retired document version installs nothing
# and leaves no run record that its later steps or its finish step could use; then the runtime for the later
# steps, the run record (bound to this SSM command; 73 when another command already runs this run id) and the PAI
# job lease (73 busy or gave up after 30 minutes, 143 cancelled while waiting).
pai_run_init
pai_params
selection='' smoke='' eula=''
if [[ $PAI_PARAMS == *Stages* ]]; then
  pai_param Stages selection
  for stage in ${selection//,/ }; do
    [[ $stage == all || " $PAI_STAGES_ALL " == *" $stage "* ]] || die 64 "Stages: unknown stage $stage (known: $PAI_STAGES_ALL)"
  done
fi
if [[ $PAI_PARAMS == *Smoke* && $PAI_PARAMS == *AcceptEula* ]]; then
  pai_param Smoke smoke
  pai_param AcceptEula eula
  [[ $smoke == no || $eula == yes ]] || die 64 "Smoke=yes needs AcceptEula=yes: starting Isaac Sim accepts NVIDIA's Omniverse licence for the smoke-test processes"
fi
pai_target
# The floor needs the proxies (the AWS CLI reads SSM through them) and the state folder (the high-water mark).
pai_proxy
pai_dirs
pai_release_floor
pai_install_runtime
rc=0
pai_py run-new "$PAI_RUN_ID" "$PAI_KIND" "$PAI_DOC" "$PAI_DOC_REV" "$PAI_RELEASE" "$PAI_IID" "$PAI_OWNER" "$PAI_ON" \
  "$PAI_COMMAND_ID" || rc=$?
case $rc in
  0) ;;
  1) die 64 "RunId $PAI_RUN_ID belongs to another PAI document on this machine; send a new RunId" ;;
  73) die 73 "run $PAI_RUN_ID already runs on this machine as another SSM command (a repeated send); this command changed nothing" ;;
  *) die "cannot write the run record of $PAI_RUN_ID (the helper's message is above)" ;;
esac
pai_step_start
say "Target: $PAI_ON $PAI_IID${PAI_OWNER:+ of $PAI_OWNER}, EDH cluster $SITE_CLUSTER_ID, Region $PAI_REGION"
rc=0
pai_py lease-acquire "$PAI_RUN_ID" "$PAI_KIND" "$PAI_DOC" "$PAI_DOC_REV" "$PAI_STEP" "$$" 1800 "$PAI_COMMAND_ID" || rc=$?
case $rc in
  0) say "PAI job lease taken for run $PAI_RUN_ID" ;;
  143) PAI_RESULT=cancelled; die 143 "cancelled while waiting for another PAI job" ;;
  *) die 73 "desktop busy: another PAI job runs here (see the line above); try again when it ends" ;;
esac
