#!/usr/bin/env bash
# The newcomer test in one command: create a throwaway EC2 "laptop" (bare Ubuntu 24.04, no inbound access, reached
# through Systems Manager only), run journey.sh on it as an ordinary user, print the report, remove the laptop.
#
#   cp edh-on-aws/tests/newcomer/newcomer.env.example edh-on-aws/tests/newcomer/newcomer.env.local   # once; fill in
#   edh-on-aws/tests/newcomer/run.sh            # the journey without a real job (about 10 minutes)
#   edh-on-aws/tests/newcomer/run.sh --live     # also runs gpu-check for real (about 25 minutes, about $1)
#   edh-on-aws/tests/newcomer/run.sh --keep     # keep the laptop afterwards (it prints how to remove it)
#
# Needs Terraform and the AWS CLI on your computer, with AWS credentials that may create an EC2 instance, an IAM role
# and a security group in the subnet's VPC. The laptop costs a few cents per run. Exit code: 0 when the journey passed.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
live=0 keep=0
for arg in "$@"; do
  case $arg in
    --live) live=1 ;;
    --keep) keep=1 ;;
    -h | --help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "unknown option $arg (see --help)" >&2; exit 2 ;;
  esac
done
cfg=${NEWCOMER_ENV:-$here/newcomer.env.local}
[[ -f $cfg ]] || { echo "Missing $cfg: copy $here/newcomer.env.example to it and fill it in." >&2; exit 2; }
# shellcheck source=/dev/null
source "$cfg"
for name in AWS_REGION SUBNET_ID EDH_TOKEN_SECRET_ARN PAI_REPO_URL PAI_REF EDH_ENDPOINT EDH_CLUSTER_ID EDH_USER; do
  [[ -n ${!name:-} ]] || { echo "Set $name in $cfg" >&2; exit 2; }
done
export AWS_REGION AWS_DEFAULT_REGION=$AWS_REGION
[[ -z ${AWS_PROFILE:-} ]] || export AWS_PROFILE

tf() { terraform -chdir="$here/laptop" "$@"; }
vars=(-var "aws_region=$AWS_REGION" -var "subnet_id=$SUBNET_ID" -var "edh_token_secret_arn=$EDH_TOKEN_SECRET_ARN")
iid=''
finish() {
  if (( keep )) && [[ -n $iid ]]; then
    echo "Kept the laptop $iid. Remove it with: terraform -chdir=$here/laptop destroy ${vars[*]}"
    return
  fi
  echo "Removing the laptop ..."
  if tf destroy -input=false -auto-approve "${vars[@]}" >"$here/laptop/destroy.log" 2>&1; then
    echo "Removed."
  else
    echo "Removal failed: see $here/laptop/destroy.log" >&2
  fi
}

echo "Creating the laptop (bare Ubuntu 24.04, no inbound access) ..."
tf init -input=false >/dev/null
trap finish EXIT
tf apply -input=false -auto-approve "${vars[@]}" >"$here/laptop/apply.log" 2>&1 || { tail -n 20 "$here/laptop/apply.log" >&2; exit 1; }
iid=$(tf output -raw instance_id)

echo "Waiting for $iid to register with Systems Manager ..."
for _ in $(seq 60); do
  n=$(aws ssm describe-instance-information --filters "Key=InstanceIds,Values=$iid" \
    --query 'length(InstanceInformationList)' --output text 2>/dev/null || echo 0)
  [[ $n == 1 ]] && break
  sleep 10
done
[[ $n == 1 ]] || { echo "The laptop did not register with Systems Manager in 10 minutes." >&2; exit 1; }

# On the laptop, as root: what a newcomer installs first (git and Python's venv), the AWS CLI for the test plumbing
# only (it reads the token secret), the token into a 0600 file of the user, then the journey as that user.
journey=$(base64 <"$here/journey.sh" | tr -d '\n')
script=$(cat <<EOF
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq git python3-venv >/dev/null
snap install aws-cli --classic >/dev/null 2>&1 || true
install -d -m 0700 -o ubuntu -g ubuntu /home/ubuntu/newcomer
umask 077
/snap/bin/aws secretsmanager get-secret-value --region '$AWS_REGION' --secret-id '$EDH_TOKEN_SECRET_ARN' \
  --query SecretString --output text | python3 -c 'import json, sys; s = sys.stdin.read().strip(); sys.stdout.write(json.loads(s)["token"] if s.startswith("{") else s)' \
  >/home/ubuntu/newcomer/token
chown ubuntu:ubuntu /home/ubuntu/newcomer/token
echo '$journey' | base64 -d >/home/ubuntu/newcomer/journey.sh
chown ubuntu:ubuntu /home/ubuntu/newcomer/journey.sh
sudo -u ubuntu -H env PAI_REPO_URL='$PAI_REPO_URL' PAI_REF='$PAI_REF' EDH_ENDPOINT='$EDH_ENDPOINT' \
  EDH_CLUSTER_ID='$EDH_CLUSTER_ID' EDH_USER='$EDH_USER' EDH_TLS_PIN='${EDH_TLS_PIN:-}' EDH_PROJECT='${EDH_PROJECT:-}' LIVE='$live' \
  EDH_TOKEN_FILE=/home/ubuntu/newcomer/token WORK=/home/ubuntu/pai-newcomer bash /home/ubuntu/newcomer/journey.sh
EOF
)
# Run Command starts commands with /bin/sh: the script itself runs under bash.
wrapped="echo $(base64 <<<"$script" | tr -d '\n') | base64 -d >/root/pai-newcomer.sh && bash /root/pai-newcomer.sh"
params=$(python3 -c 'import json, sys; print(json.dumps({"commands": [sys.stdin.read()], "executionTimeout": ["3600"]}))' <<<"$wrapped")
cid=$(aws ssm send-command --instance-ids "$iid" --document-name AWS-RunShellScript \
  --comment "PAI newcomer journey" --parameters "$params" --query Command.CommandId --output text)
echo "Running the newcomer journey on the laptop (command $cid) ..."
status=InProgress
while [[ $status == Pending || $status == InProgress || $status == Delayed ]]; do
  sleep 15
  status=$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$iid" --query Status --output text 2>/dev/null || echo Pending)
done
echo
aws ssm get-command-invocation --command-id "$cid" --instance-id "$iid" --query StandardOutputContent --output text \
  | grep -E '^JOURNEY|^    \| ' || true
echo
[[ $status == Success ]] && { echo "Newcomer journey passed."; exit 0; }
echo "Newcomer journey did not pass (status $status)." >&2
aws ssm get-command-invocation --command-id "$cid" --instance-id "$iid" --query StandardErrorContent --output text \
  | tail -n 15 >&2 || true
exit 1
