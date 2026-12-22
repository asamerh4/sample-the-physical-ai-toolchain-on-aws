# shellcheck shell=bash
# s20-docker (add-on): Docker Engine at pinned versions from download.docker.com (keyring fingerprint pinned), rootless
# for the desktop owner only. The root daemon, its socket and the root containerd stay disabled; nobody joins the
# docker group (that group is root on the desktop); no TCP socket. The owner's daemon is a system-wide user unit that
# starts only for the owner (ConditionUser), with its configuration in /etc/pai/docker/<owner> (root-owned, CDI on)
# and its data in /var/cache/pai/<owner>/docker. Docker's rootless setup tool never runs, so nothing is written into
# the owner's home. Mode=remove undoes the unit, linger, the folders and the packages.
pai_enter
pai_owner_ids
unit=pai-docker-rootless.service
config=/etc/pai/docker/$PAI_OWNER/daemon.json
packages=(docker-ce docker-ce-cli containerd.io docker-ce-rootless-extras docker-buildx-plugin docker-compose-plugin)
pai_quick() {
  [[ -f /etc/systemd/user/$unit && -f $config ]] && dpkg-query -W -f='${Version}' docker-ce 2>/dev/null | grep -qx "$PIN_DOCKER_VERSION"
}
if [[ $PAI_MODE == remove ]]; then
  systemctl --global disable "$unit" >/dev/null 2>&1 || true
  systemctl --user -M "$PAI_OWNER@" stop "$unit" >/dev/null 2>&1 || true
  loginctl disable-linger "$PAI_OWNER" >/dev/null 2>&1 || true
  rm -f "/etc/systemd/user/$unit" /etc/profile.d/z60-pai-docker.sh
  rm -rf "/etc/pai/docker/$PAI_OWNER"
  as_owner -- unshare --user --map-root-user --map-auto rm -rf "$PAI_OWNER_CACHE/docker" || true
  pai_quiet on
  "${PAI_APT[@]}" purge "${packages[@]}" || true
  pai_quiet off
  rm -f /etc/apt/sources.list.d/pai-docker.list /etc/apt/preferences.d/pai-docker /usr/share/keyrings/pai-docker.gpg
  pai_py marker-del addons docker
  say "Docker removed"
  exit 0
fi
pai_stage
keyring=/usr/share/keyrings/pai-docker.gpg
pai_keyring "$PIN_DOCKER_KEY_URL" "$PIN_DOCKER_KEY_FINGERPRINT" "$keyring"
pai_put /etc/apt/sources.list.d/pai-docker.list 0644 <<<"deb [arch=amd64 signed-by=$keyring] $PIN_DOCKER_REPO noble stable"
pai_origin_pin pai-docker "$PIN_DOCKER_REPO" "${packages[@]}"
pai_apt_ready
pai_apt_install "docker-ce=$PIN_DOCKER_VERSION" "docker-ce-cli=$PIN_DOCKER_VERSION" \
  "docker-ce-rootless-extras=$PIN_DOCKER_VERSION" "containerd.io=$PIN_DOCKER_CONTAINERD_VERSION" \
  "docker-buildx-plugin=$PIN_DOCKER_BUILDX_VERSION" "docker-compose-plugin=$PIN_DOCKER_COMPOSE_VERSION" uidmap slirp4netns \
  dbus-user-session
systemctl disable --now docker.socket docker.service containerd.service >/dev/null 2>&1 || true
members=$(getent group docker | cut -d: -f4)
[[ -z $members ]] || warn "the docker group has members ($members): that group is root on this desktop"
install -d -m 0755 /etc/pai /etc/pai/docker "/etc/pai/docker/$PAI_OWNER"
pai_put "$config" 0644 <<EOF
{"data-root": "$PAI_OWNER_CACHE/docker", "features": {"cdi": true}}
EOF
pai_put "/etc/systemd/user/$unit" 0644 <<EOF
[Unit]
Description=Docker Engine, rootless (PAI desktop software)
ConditionUser=$PAI_OWNER

[Service]
Environment=PATH=/usr/bin:/sbin:/usr/sbin:/bin
ExecStart=/usr/bin/dockerd-rootless.sh --config-file $config
ExecReload=/bin/kill -s HUP \$MAINPID
TimeoutSec=0
RestartSec=2
Restart=always
StartLimitBurst=3
StartLimitIntervalSec=60
LimitNOFILE=infinity
LimitNPROC=infinity
Delegate=yes
Type=notify
NotifyAccess=all
KillMode=mixed

[Install]
WantedBy=default.target
EOF
systemctl --global enable "$unit" >/dev/null
pai_put /etc/profile.d/z60-pai-docker.sh 0644 <<EOF
if [ "\$(id -u)" = "$PAI_UID" ] && [ -z "\${DOCKER_HOST:-}" ]; then DOCKER_HOST=unix:///run/user/$PAI_UID/docker.sock; export DOCKER_HOST; fi
EOF
as_owner -- mkdir -p -m 0700 "$PAI_OWNER_CACHE/docker"
loginctl enable-linger "$PAI_OWNER"
for i in 1 2 3 4 5 6; do [[ -d /run/user/$PAI_UID ]] && break; sleep 5; done
systemctl --user -M "$PAI_OWNER@" daemon-reload >/dev/null 2>&1 || true
systemctl --user -M "$PAI_OWNER@" restart "$unit" || die "the owner's rootless Docker daemon does not start (journalctl --user -u $unit as $PAI_OWNER)"
info=$PAI_TMP/docker-info.$$
for i in 1 2 3 4 5 6; do
  as_owner DOCKER_HOST="unix:///run/user/$PAI_UID/docker.sock" -- docker info >"$info" 2>&1 && break
  sleep 5
done
grep -q 'rootless' "$info" || { tail -n 5 "$info"; rm -f "$info"; die "Docker does not run rootless for $PAI_OWNER"; }
rm -f "$info"
say "Docker runs rootless for $PAI_OWNER; DOCKER_HOST points at unix:///run/user/$PAI_UID/docker.sock in new login shells"
pai_stage_done owner="$PAI_OWNER"
