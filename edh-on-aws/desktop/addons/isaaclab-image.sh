# shellcheck shell=bash
# s20-isaaclab-image (add-on): the team's PAI Isaac Lab container image from this account's ECR. Repository and tag
# come from the site file (a caller cannot choose an image); the tag is resolved to its digest with the desktop
# role's read-only ECR grant, and the image is pulled by digest into the desktop owner's rootless Podman storage.
# The short-lived registry token goes from the AWS CLI straight to Podman's standard input and into an owner-only
# auth file under the owner's local cache, which is removed again: it is never printed and never on a command line.
# Needs the owner's session folder /run/user/<uid> (sign in to the desktop once). Mode=remove deletes the image.
pai_enter
[[ -n $SITE_ISAAC_LAB_IMAGE_REPOSITORY ]] || die 69 "no Isaac Lab image is configured for this EDH cluster (site file: isaac_lab_image)"
pai_owner_ids
account=$(pai_imds dynamic/instance-identity/document | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["accountId"])')
[[ $account =~ ^[0-9]{12}$ ]] || die "instance metadata gives no account id"
registry=$account.dkr.ecr.$PAI_REGION.$PAI_DOMAIN
image=$registry/$SITE_ISAAC_LAB_IMAGE_REPOSITORY
auth=$PAI_CTX/registry-auth.json
podman_env=(XDG_RUNTIME_DIR="/run/user/$PAI_UID" CONTAINERS_STORAGE_CONF=/etc/pai/containers/storage.conf)
pai_cleanup() { as_owner -- rm -f "$auth" >/dev/null 2>&1 || true; }
pai_quick() {
  local digest
  digest=$(pai_py marker-field addons isaaclab-image digest)
  [[ -n $digest && -d /run/user/$PAI_UID ]] && as_owner "${podman_env[@]}" -- podman image exists "$image@$digest"
}
if [[ $PAI_MODE == remove ]]; then
  digest=$(pai_py marker-field addons isaaclab-image digest)
  if [[ -n $digest && -d /run/user/$PAI_UID ]]; then
    as_owner "${podman_env[@]}" -- podman rmi "$image@$digest" >/dev/null 2>&1 || true
  fi
  pai_py marker-del addons isaaclab-image
  say "Isaac Lab image removed from $PAI_OWNER's container storage"
  exit 0
fi
pai_stage
[[ -d /run/user/$PAI_UID ]] || die 69 "sign in to the desktop once (the owner's session folder /run/user/$PAI_UID is missing), then run the add-on again"
pai_need_gb 30 "the Isaac Lab container image"
digest=$(aws ecr batch-get-image --region "$PAI_REGION" --repository-name "$SITE_ISAAC_LAB_IMAGE_REPOSITORY" \
  --image-ids "imageTag=$SITE_ISAAC_LAB_IMAGE_TAG" --query 'images[0].imageId.imageDigest' --output text 2>/dev/null) \
  || die "cannot resolve $SITE_ISAAC_LAB_IMAGE_REPOSITORY:$SITE_ISAAC_LAB_IMAGE_TAG: the desktop role needs the read-only ECR policy of the one-time setup"
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]] || die "the tag $SITE_ISAAC_LAB_IMAGE_TAG does not resolve to an image digest"
say "Pulling $SITE_ISAAC_LAB_IMAGE_REPOSITORY:$SITE_ISAAC_LAB_IMAGE_TAG as $digest"
aws ecr get-login-password --region "$PAI_REGION" \
  | as_owner "${podman_env[@]}" -- podman login --authfile "$auth" --username AWS --password-stdin "$registry" >/dev/null \
  || die "the registry login for $PAI_OWNER failed"
as_owner "${podman_env[@]}" -- podman pull --quiet --authfile "$auth" "$image@$digest" >/dev/null || die "podman pull failed"
pai_cleanup
pai_stage_done digest="$digest" image="$image:$SITE_ISAAC_LAB_IMAGE_TAG"
