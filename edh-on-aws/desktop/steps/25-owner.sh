# shellcheck shell=bash
# s25-owner (always): the desktop owner's local cache folder and subordinate IDs, the team's non-secret EDH settings
# in /etc/pai, and the owner's GNOME settings. The owner comes from EDH's instance tag, never from a parameter.
# Whatever runs as the owner gets HOME and the XDG folders under /var/cache/pai/<owner>/.pai-ctx; only the GNOME
# settings write to the home folder on EFS (the owner's dconf database).
pai_enter
if [[ $PAI_ON == builder ]]; then
  say "PAI image builder: no owner, and no cluster settings go into an image"
  exit 0
fi
session_owner=$(pai_py env-get "$PAI_ROOT/etc/environment" EDH_DCV_SESSION_OWNER)
session_owner=${session_owner#*=}
[[ -z $session_owner || $session_owner == "$PAI_OWNER" ]] || die "EDH's session owner ($session_owner) is not the owner tag ($PAI_OWNER)"
pai_owner_ids
# The cache folder: created by root inside root-owned /var/cache/pai, then everything in it is the owner's.
if [[ -L $PAI_OWNER_CACHE ]] || { [[ -e $PAI_OWNER_CACHE ]] && [[ $(stat -c %u "$PAI_OWNER_CACHE") != "$PAI_UID" ]]; }; then
  die "$PAI_OWNER_CACHE exists but is not a folder of $PAI_OWNER"
fi
install -d -o "$PAI_UID" -g "$PAI_GID" -m 0700 "$PAI_OWNER_CACHE"
as_owner -- mkdir -p -m 0700 "$PAI_CTX" "$PAI_CTX/config" "$PAI_CTX/cache" "$PAI_CTX/data"
say "Owner $PAI_OWNER (UID $PAI_UID): local cache $PAI_OWNER_CACHE"
# Subordinate IDs for rootless containers: one range per UID, above every ID the directory assigns, so ranges never
# repeat across the owner's desktops (homes are shared) and never cover a real user.
(( PAI_UID >= SITE_SUBID_UID_OFFSET && PAI_UID <= SITE_DIRECTORY_MAX_ID && PAI_GID <= SITE_DIRECTORY_MAX_ID )) \
  || die "UID $PAI_UID or GID $PAI_GID of $PAI_OWNER lies outside $SITE_SUBID_UID_OFFSET-$SITE_DIRECTORY_MAX_ID, the directory range the subordinate IDs are planned for (site file: subordinate_ids)"
start=$((SITE_SUBID_BASE + (PAI_UID - SITE_SUBID_UID_OFFSET) * 65536))
pai_py subid "$PAI_OWNER" "$PAI_UID" "$start" 65536 /etc/subuid /etc/subgid || die "no subordinate IDs for $PAI_OWNER (line above)"
say "Subordinate IDs of $PAI_OWNER: $start-$((start + 65535))"
# The team's EDH settings, converged on every run (a new pin or CA reaches the desktop without a revision).
install -d -m 0755 "$PAI_ROOT/etc/pai"
ca_file=''
if [[ -n $SITE_EDH_CA_BUNDLE_B64 ]]; then
  pem=$(mktemp "$PAI_TMP/ca.XXXXXX")
  base64 -d <<<"$SITE_EDH_CA_BUNDLE_B64" >"$pem"
  openssl x509 -noout -in "$pem" || die "the team's EDH CA bundle is not a PEM certificate"
  pai_put "$PAI_ROOT/etc/pai/edh-ca.pem" 0644 <"$pem"
  rm -f "$pem"
  ca_file=/etc/pai/edh-ca.pem
else
  rm -f "$PAI_ROOT/etc/pai/edh-ca.pem"
fi
pai_py team-config "$SITE_CLUSTER_ID" "$SITE_EDH_ENDPOINT" "$SITE_EDH_TLS_PIN_SHA256" "$ca_file" "$SITE_EDH_REGION" \
  | pai_put "$PAI_ROOT/etc/pai/config.json" 0644
say "Team EDH settings: /etc/pai/config.json"
# The owner's GNOME settings, written as the owner into the owner's dconf database (~/.config/dconf/user). A running
# session's own bus applies them at once (a private bus would leave that session with its old values, which it writes
# back later); without a session, a private bus stores them for the next sign-in.
owner_home=$(getent passwd -- "$PAI_OWNER" | cut -d: -f6)
bus=/run/user/$PAI_UID/bus
if [[ -S $bus ]]; then
  gnome=(as_owner XDG_CONFIG_HOME="$owner_home/.config" XDG_RUNTIME_DIR="/run/user/$PAI_UID"
    DBUS_SESSION_BUS_ADDRESS="unix:path=$bus" -- bash -e -s)
else
  gnome=(as_owner XDG_CONFIG_HOME="$owner_home/.config" -- dbus-run-session -- bash -e -s)
fi
if [[ $owner_home == /* && -d $owner_home ]] && "${gnome[@]}" <<'EOF'; then
# No screen lock / screensaver
gsettings set org.gnome.desktop.screensaver lock-enabled false
gsettings set org.gnome.desktop.screensaver idle-activation-enabled false
gsettings set org.gnome.desktop.lockdown disable-lock-screen true

# No idle blanking or display sleep
gsettings set org.gnome.desktop.session idle-delay 0
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing'
gsettings set org.gnome.settings-daemon.plugins.power idle-dim false

# No "application is not responding" dialog while Isaac Sim is loading
gsettings set org.gnome.mutter check-alive-timeout 0
EOF
  say "GNOME settings of $PAI_OWNER: no screen lock, no idle blanking, no not-responding dialog"
else
  warn "not all GNOME settings of $PAI_OWNER were applied"
fi
