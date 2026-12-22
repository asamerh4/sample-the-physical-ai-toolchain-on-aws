#!/usr/bin/env bash
# Build and push the cosmos3-job image (image key cosmos3-job of the EDH job catalog). It never moves a tag.
#
#   build.sh --codebuild <project>   from your computer: runs this build in an existing AWS CodeBuild project that is
#                                    privileged and sets ECR_REPO_URI, for example the Cosmos image build project of
#                                    cosmos-on-aws/infra (enable_image_builds = true). Nothing is built locally.
#   build.sh                         the build itself (CodeBuild, or any linux/amd64 machine with Docker and AWS
#                                    credentials that may pull from and push to ECR_REPO_URI).
#
# ECR_REPO_URI is <account>.dkr.ecr.<region>.amazonaws.com/<project>/cosmos3. The image tag names its inputs:
# cosmos3-job-<12 hex of the Dockerfile, the entrypoint and the pins>, so the same files give the same tag and an
# existing tag is never pushed again. The last line is: COSMOS3_IMAGE <pushed|exists> <uri>:<tag> <digest>.
set -euo pipefail
cd "$(dirname "$0")"
FILES=(Dockerfile cosmos3_job.py versions.env build.sh)

if [[ ${1:-} == --codebuild ]]; then
  project=${2:?usage: build.sh --codebuild <project>}
  command -v aws >/dev/null || { echo "the AWS CLI v2 is required" >&2; exit 2; }
  context=$(tar -cf - "${FILES[@]}" | gzip -9n | base64 | tr -d '\n')
  spec=$(printf '%s\n' 'version: 0.2' 'env:' '  shell: bash' 'phases:' '  build:' '    commands:' \
    "      - mkdir -p /tmp/cosmos3-job && cd /tmp/cosmos3-job && echo '$context' | base64 -d | tar -xzf -" \
    '      - cd /tmp/cosmos3-job && bash build.sh')
  id=$(aws codebuild start-build --project-name "$project" --buildspec-override "$spec" --query build.id --output text)
  echo "started $id (about 15 to 25 minutes; the base image is about 30 GB)"
  while :; do
    status=$(aws codebuild batch-get-builds --ids "$id" --query 'builds[0].buildStatus' --output text)
    [[ $status == IN_PROGRESS ]] || break
    sleep 30
  done
  group=$(aws codebuild batch-get-builds --ids "$id" --query 'builds[0].logs.groupName' --output text)
  aws logs filter-log-events --log-group-name "$group" --log-stream-names "${id#*:}" \
    --filter-pattern '"COSMOS3_"' --query 'events[].message' --output text | tr '\t' '\n' | grep -E '^COSMOS3_' || true
  echo "build $id: $status"
  [[ $status == SUCCEEDED ]]
  exit
fi

: "${ECR_REPO_URI:?set ECR_REPO_URI to <registry>/<project>/cosmos3}"
REGION=${AWS_DEFAULT_REGION:-${AWS_REGION:?set AWS_DEFAULT_REGION}}
REGISTRY=${ECR_REPO_URI%%/*} REPO=${ECR_REPO_URI#*/}
pin() { awk -F= -v k="$1" '$1 == k { sub(/^[^=]*=/, ""); v = $0 } END { print v }' versions.env; }
BASE_SOURCE=$(pin BASE_SOURCE) BASE_DIGEST=$(pin BASE_PLATFORM_DIGEST)
[[ $BASE_SOURCE =~ @sha256:[0-9a-f]{64}$ && $BASE_DIGEST =~ ^sha256:[0-9a-f]{64}$ ]] \
  || { echo "pin BASE_SOURCE (by digest) and BASE_PLATFORM_DIGEST in versions.env" >&2; exit 2; }

digest_of() {  # TAG or DIGEST -> the image digest in REPO, or nothing (needs only ecr:BatchGetImage)
  local id=imageTag=$1
  [[ $1 == sha256:* ]] && id=imageDigest=$1
  aws ecr batch-get-image --region "$REGION" --repository-name "$REPO" --image-ids "$id" \
    --query 'images[0].imageId.imageDigest' --output text 2>/dev/null | grep -E '^sha256:[0-9a-f]{64}$' || true
}
TAG=cosmos3-job-$(cat "${FILES[@]:0:3}" | sha256sum | cut -c1-12)
if [[ -n $(digest_of "$TAG") ]]; then
  echo "COSMOS3_IMAGE exists $ECR_REPO_URI:$TAG $(digest_of "$TAG")"
  exit 0
fi
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null

# The base, copied once into this repository: builds then pull it in-Region, and Docker Hub sees one pull per digest.
if [[ -z $(digest_of "$BASE_DIGEST") ]]; then
  copy=vllm-omni-cosmos3-${BASE_SOURCE##*sha256:}
  copy=${copy:0:30}
  for attempt in 1 2 3 4 5; do
    docker pull --platform linux/amd64 "$BASE_SOURCE" && break
    (( attempt < 5 )) || { echo "cannot pull $BASE_SOURCE (Docker Hub rate limit?)" >&2; exit 3; }
    sleep $(( attempt * 60 ))
  done
  docker tag "$BASE_SOURCE" "$ECR_REPO_URI:$copy"
  docker push "$ECR_REPO_URI:$copy" >/dev/null
  [[ $(digest_of "$copy") == "$BASE_DIGEST" ]] \
    || { echo "the copy of $BASE_SOURCE has digest $(digest_of "$copy"), not $BASE_DIGEST" >&2; exit 3; }
fi
docker build --platform linux/amd64 --build-arg BASE_IMAGE="$ECR_REPO_URI@$BASE_DIGEST" \
  --build-arg BASE_SOURCE="$BASE_SOURCE" -t "$ECR_REPO_URI:$TAG" .
[[ -z $(digest_of "$TAG") ]] || { echo "$TAG appeared during the build; not pushing" >&2; exit 4; }
docker push "$ECR_REPO_URI:$TAG" >/dev/null
echo "COSMOS3_IMAGE pushed $ECR_REPO_URI:$TAG $(digest_of "$TAG")"
