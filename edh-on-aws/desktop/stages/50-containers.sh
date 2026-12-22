# shellcheck shell=bash
# s50-containers (revision): rootless Podman from Ubuntu and the NVIDIA Container Toolkit (pinned version, signed
# repository with a pinned key fingerprint), with CDI generated from EDH's driver by the toolkit's own
# nvidia-cdi-refresh units. Rootless storage for users with a PAI cache folder comes from /etc/pai/containers
# (the system-wide storage.conf stays untouched). Never: a docker group, a daemon, a published port, --privileged,
# or a relaxed user-namespace setting.
pai_enter
pai_quick() {
  dpkg-query -W -f='${Version}' nvidia-container-toolkit 2>/dev/null | grep -qx "$PIN_NVIDIA_CTK_VERSION" \
    && command -v podman >/dev/null && [[ -f /etc/pai/containers/storage.conf ]] \
    && { [[ $PAI_ON == builder ]] || nvidia-ctk cdi list 2>/dev/null | grep -q 'nvidia.com/gpu=all'; }
}
pai_stage
pai_apt_ready
# shellcheck disable=SC2086
pai_apt_install $PIN_CONTAINER_APT_PACKAGES
keyring=/usr/share/keyrings/pai-nvidia-container-toolkit.gpg
pai_keyring "$PIN_NVIDIA_CTK_KEY_URL" "$PIN_NVIDIA_CTK_KEY_FINGERPRINT" "$keyring"
pai_put /etc/apt/sources.list.d/pai-nvidia-container-toolkit.list 0644 <<<"deb [signed-by=$keyring] $PIN_NVIDIA_CTK_REPO /"
pai_origin_pin pai-nvidia-container-toolkit "$PIN_NVIDIA_CTK_REPO" \
  nvidia-container-toolkit nvidia-container-toolkit-base libnvidia-container1 libnvidia-container-tools
pai_apt_ready
version=$PIN_NVIDIA_CTK_VERSION
pai_apt_install "nvidia-container-toolkit=$version" "nvidia-container-toolkit-base=$version" \
  "libnvidia-container-tools=$version" "libnvidia-container1=$version"
! command -v nvidia-smi >/dev/null || [[ $PAI_ON == desktop ]] || die "a package brought nvidia-smi onto the builder"
pai_progress 1 2 steps "packages installed"
# CDI: the toolkit's units write /var/run/cdi/nvidia.yaml at boot and when a driver changes; generate it now from
# EDH's driver (desktops only). Nothing is shipped under /etc/cdi.
systemctl enable nvidia-cdi-refresh.path nvidia-cdi-refresh.service >/dev/null 2>&1 \
  || die "the toolkit's nvidia-cdi-refresh units are missing (the pinned toolkit must be 1.18 or later)"
if [[ $PAI_ON == desktop ]]; then
  systemctl start nvidia-cdi-refresh.path >/dev/null 2>&1 || true
  install -d -m 0755 /var/run/cdi
  nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml >/dev/null || die "nvidia-ctk cannot generate the CDI spec from EDH's driver"
  nvidia-ctk cdi list | grep -q 'nvidia.com/gpu=all' || die "the CDI spec lists no nvidia.com/gpu=all"
fi
install -d -m 0755 /etc/pai /etc/pai/containers
pai_put /etc/pai/containers/storage.conf 0644 <<'EOF'
[storage]
driver = "overlay"
runroot = "/run/containers/storage"
graphroot = "/var/lib/containers/storage"
rootless_storage_path = "/var/cache/pai/$USER/containers/storage"
EOF
# The owner's rootless Podman, checked with throwaway storage (the owner's own storage stays untouched). Needs the
# owner's session folder /run/user/<uid>; without it the check waits for a run after the owner signs in.
if [[ $PAI_ON == desktop ]]; then
  pai_owner_ids
  if ! as_owner -- unshare --user --map-root-user true >/dev/null 2>&1; then
    die "rootless containers are blocked: the kernel refuses unprivileged user namespaces (kernel.apparmor_restrict_unprivileged_userns=$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo '?')). PAI does not relax it; that is a decision for whoever administers EDH"
  fi
  if [[ -d /run/user/$PAI_UID ]]; then
    scratch=$PAI_CTX/podman-check
    info=$PAI_TMP/podman-info.$$
    as_owner XDG_RUNTIME_DIR="/run/user/$PAI_UID" CONTAINERS_STORAGE_CONF=/etc/pai/containers/storage.conf -- \
      podman --root "$scratch/root" --runroot "$scratch/run" --tmpdir "$scratch/tmp" info >"$info" 2>&1 || true
    as_owner -- bash -c '[[ -f $1/tmp/pause.pid ]] && kill "$(cat "$1/tmp/pause.pid")"' _ "$scratch" >/dev/null 2>&1 || true
    as_owner -- podman unshare rm -rf "$scratch" >/dev/null 2>&1 || as_owner -- rm -rf "$scratch" || true
    if ! grep -Eq '^ +rootless: true' "$info"; then
      tail -n 5 "$info"
      rm -f "$info"
      die "rootless Podman does not work for $PAI_OWNER (podman info above)"
    fi
    rm -f "$info"
    say "Rootless Podman works for $PAI_OWNER"
  else
    say "Rootless Podman for $PAI_OWNER is checked once the owner has signed in to the desktop"
  fi
fi
pai_progress 2 2 steps "configured"
pai_stage_done
