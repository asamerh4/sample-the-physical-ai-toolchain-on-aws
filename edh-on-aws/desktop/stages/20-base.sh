# shellcheck shell=bash
# s20-base (revision): apt hygiene, the base packages (through the apt guard, without recommends), uv, PAI's
# unattended-upgrades deny list, the installer and smoke-test accounts, the cache root and the cache snippet.
# EDH's periodic apt settings and its kernel holds stay as EDH left them: preflight verifies them.
pai_enter
pai_quick() {
  [[ $(/usr/local/bin/uv --version 2>/dev/null) == "uv $PIN_UV_VERSION"* ]] && id "$PAI_INSTALLER" >/dev/null 2>&1 \
    && id "$PAI_SMOKE_USER" >/dev/null 2>&1 && [[ -f /etc/profile.d/z50-pai-desktop.sh ]]
}
pai_stage
pai_apt_ready
# shellcheck disable=SC2086
pai_apt_install $PIN_BASE_APT_PACKAGES
# Unattended upgrades never touch the kernel or EDH's GPU driver, also where a team turns them on. The option name
# is unattended-upgrades' own; it is a deny list.
pai_put /etc/apt/apt.conf.d/52pai-kernel-denylist 0644 <<'EOF'
// PAI desktop software: unattended upgrades never change the kernel or the GPU driver (both belong to EDH).
Unattended-Upgrade::Package-Blacklist { "linux-image-"; "linux-modules-"; "linux-headers-"; "linux-tools-"; "linux-aws"; "nvidia-"; "libnvidia-"; };
EOF
# Local system accounts without a login shell or sudo: pai-installer runs every download and build; pai-smoke runs
# the checks and the smoke test, so no check runs as a user of the desktop.
for account in "$PAI_INSTALLER:$PAI_INSTALLER_HOME" "$PAI_SMOKE_USER:/var/lib/pai-smoke"; do
  name=${account%%:*} home=${account#*:}
  if entry=$(getent passwd "$name"); then
    IFS=: read -r _ _ uid _ <<<"$entry"
    grep -q "^$name:" /etc/passwd && (( uid < 1000 )) || die "the account $name exists, but not as a local system account"
  else
    useradd --system --user-group --home-dir "$home" --shell /usr/sbin/nologin --comment "PAI desktop software" "$name"
  fi
  install -d -o "$name" -g "$name" -m 0700 "$home"
done
as_installer -- mkdir -p -m 0700 "$PAI_INSTALLER_HOME/downloads"
# uv: the archive is checked against its pinned digest in a root-only folder, then only the two binaries are used.
pai_download "$PIN_UV_URL" "$PAI_INSTALLER_HOME/downloads/uv-$PIN_UV_VERSION.tar.gz" "$PIN_UV_SHA256"
work=$(mktemp -d "$PAI_TMP/uv.XXXXXX")
install -m 0600 "$PAI_INSTALLER_HOME/downloads/uv-$PIN_UV_VERSION.tar.gz" "$work/uv.tar.gz"
pai_sha_ok "$work/uv.tar.gz" "$PIN_UV_SHA256" || die "the uv archive changed after its check"
tar -xzf "$work/uv.tar.gz" -C "$work" --no-same-owner --no-same-permissions \
  uv-x86_64-unknown-linux-gnu/uv uv-x86_64-unknown-linux-gnu/uvx
for tool in uv uvx; do pai_put "/usr/local/bin/$tool" 0755 <"$work/uv-x86_64-unknown-linux-gnu/$tool"; done
rm -rf "$work"
say "uv $(/usr/local/bin/uv --version)"
# Per-user caches on the local disk, never on the EFS home: only for a folder /var/cache/pai/<user> that the user
# owns with mode 0700 (stage owner creates it for the desktop owner), and only for variables the user has not set.
pai_put /etc/profile.d/z50-pai-desktop.sh 0644 <<'EOF'
# shellcheck shell=sh
pai_c="/var/cache/pai/$(id -un 2>/dev/null)"
if [ -d "$pai_c" ] && [ ! -L "$pai_c" ] && [ -O "$pai_c" ] && [ "$(stat -c %a "$pai_c" 2>/dev/null)" = 700 ]; then
  : "${UV_CACHE_DIR:=$pai_c/uv}" "${PIP_CACHE_DIR:=$pai_c/pip}" "${HF_HUB_CACHE:=$pai_c/huggingface/hub}"
  : "${TORCH_HOME:=$pai_c/torch}" "${CUDA_CACHE_PATH:=$pai_c/nv/ComputeCache}" "${WARP_CACHE_PATH:=$pai_c/warp}"
  export UV_CACHE_DIR PIP_CACHE_DIR HF_HUB_CACHE TORCH_HOME CUDA_CACHE_PATH WARP_CACHE_PATH
  if [ -z "${CONTAINERS_STORAGE_CONF:-}" ] && [ -f /etc/pai/containers/storage.conf ]; then
    CONTAINERS_STORAGE_CONF=/etc/pai/containers/storage.conf
    export CONTAINERS_STORAGE_CONF
  fi
fi
unset pai_c
EOF
# Amazon Time Sync for chrony, as EDH intends (Ubuntu's chrony reads only sources.d files ending in .sources).
if [[ -d /etc/chrony/sources.d ]]; then
  pai_put /etc/chrony/sources.d/pai-amazon-time-sync.sources 0644 <<<'server 169.254.169.123 prefer iburst minpoll 4 maxpoll 4'
  chronyc reload sources >/dev/null 2>&1 || true
fi
pai_stage_done
