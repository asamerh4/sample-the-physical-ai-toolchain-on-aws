# shellcheck shell=bash
# s20-ros2 (add-on): ROS 2 Jazzy from packages.ros.org, through the pinned ros2-apt-source package (keyring and
# sources entry; the keyring's fingerprint is checked too). Never sourced from /etc/profile.d, /etc/bash.bashrc or
# /etc/environment, because its PYTHONPATH breaks Isaac Sim's Python: pai-ros2-shell starts a shell with ROS 2,
# with DDS discovery on this host only unless the user widens it. Mode=remove takes the ROS 2 packages, the
# helper and the apt source off again.
pai_enter
pai_quick() { [[ -f /opt/ros/jazzy/setup.bash && -x /usr/local/bin/pai-ros2-shell && -f /etc/ros/rosdep/sources.list.d/20-default.list ]]; }
if [[ $PAI_MODE == remove ]]; then
  mapfile -t ros < <(dpkg-query -W -f='${Package} ${Status}\n' 'ros-jazzy-*' ros-dev-tools ros2-apt-source 2>/dev/null \
    | awk '$NF == "installed" {print $1}')
  pai_quiet on
  (( ${#ros[@]} == 0 )) || "${PAI_APT[@]}" purge "${ros[@]}"
  pai_quiet off
  rm -f /usr/local/bin/pai-ros2-shell /etc/apt/preferences.d/pai-ros2
  pai_py marker-del addons ros2
  say "ROS 2 removed (packages from Ubuntu that it pulled in stay)"
  exit 0
fi
pai_stage
pai_apt_ready
downloads=$PAI_INSTALLER_HOME/downloads
pai_download "$PIN_ROS2_APT_SOURCE_URL" "$downloads/ros2-apt-source.deb" "$PIN_ROS2_APT_SOURCE_SHA256"
work=$(mktemp -d "$PAI_TMP/ros2.XXXXXX")
install -m 0644 "$downloads/ros2-apt-source.deb" "$work/ros2-apt-source.deb"
pai_sha_ok "$work/ros2-apt-source.deb" "$PIN_ROS2_APT_SOURCE_SHA256" || die "the ros2-apt-source package changed after its check"
dpkg-deb --fsys-tarfile "$work/ros2-apt-source.deb" | tar -xO ./usr/share/keyrings/ros2-archive-keyring.gpg >"$work/key.gpg"
fingerprint=$(GNUPGHOME=$work gpg --batch --with-colons --show-keys "$work/key.gpg" 2>/dev/null | awk -F: '$1 == "fpr" {print $10; exit}')
GNUPGHOME=$work gpgconf --kill all 2>/dev/null || true
[[ $fingerprint == "$PIN_ROS2_KEY_FINGERPRINT" ]] || die "refusing ROS 2's apt source: its keyring's fingerprint is not the pinned one"
pai_apt_install "$work/ros2-apt-source.deb"
rm -rf "$work"
# Packages that Ubuntu also provides keep coming from Ubuntu.
printf 'Package: *\nPin: origin "packages.ros.org"\nPin-Priority: 400\n' | pai_put /etc/apt/preferences.d/pai-ros2 0644
pai_apt_ready
# shellcheck disable=SC2086
pai_apt_install $PIN_ROS2_APT_PACKAGES
# rosdep's default sources (fetched by the installer account); every user runs `rosdep update` for themselves.
install -d -m 0755 /etc/ros /etc/ros/rosdep /etc/ros/rosdep/sources.list.d
pai_fetch https://raw.githubusercontent.com/ros/rosdistro/master/rosdep/sources.list.d/20-default.list \
  "$downloads/20-default.list" || die "cannot fetch rosdep's default sources list"
grep -vE '^[[:space:]]*(#|$)|^(yaml|gbpdistro) https://raw[.]githubusercontent[.]com/ros/rosdistro/master/[A-Za-z0-9_./-]+( [a-z0-9]+)*$' \
  "$downloads/20-default.list" && die "rosdep's default sources list has unexpected lines"
pai_put /etc/ros/rosdep/sources.list.d/20-default.list 0644 <"$downloads/20-default.list"
pai_put /usr/local/bin/pai-ros2-shell 0755 <<'EOF'
#!/bin/bash
# pai-ros2-shell [COMMAND...]: a shell (or COMMAND) with ROS 2 Jazzy sourced. ROS 2 is never sourced system-wide,
# because its PYTHONPATH breaks Isaac Sim's Python. DDS discovery stays on this host unless you set
# ROS_AUTOMATIC_DISCOVERY_RANGE yourself. Run `rosdep update` once as yourself.
export ROS_AUTOMATIC_DISCOVERY_RANGE="${ROS_AUTOMATIC_DISCOVERY_RANGE:-LOCALHOST}"
set +u
. /opt/ros/jazzy/setup.bash
if [[ $# -gt 0 ]]; then exec "$@"; fi
exec bash -i
EOF
as_installer -- bash -lc '[[ :${PYTHONPATH:-}: != *:/opt/ros/* ]]' || die "a login shell has ROS 2 on its PYTHONPATH"
pai_stage_done
