# shellcheck shell=bash
# s30-isaacsim (revision): NVIDIA Isaac Sim, standalone, in /opt/isaacsim/<version> (built root-owned; s70-owner-trees
# hands it to the desktop owner), switched in through /opt/isaacsim/current; the previous version stays until nothing runs from it.
# Convergent: outside repair mode, a tree whose install record holds the pinned SHA-256 (and this layout) is kept,
# and only the launchers are converged. Otherwise pai-installer downloads the archive (resumable; it must match its
# pinned SHA-256) and extracts it, and the archive is deleted once the tree is in place (13 GB less on the disk and
# in every image; a repair downloads it again). A new tree has none of Isaac Lab's links into its pip_prebundle
# folders, so it clears the isaaclab stage's marker: s40-isaaclab, later in this document, rebuilds (or the next
# install does). Never sets the licence or privacy variables system-wide and never writes /etc/ld.so.preload.
pai_enter
tree=/opt/isaacsim/$PIN_ISAAC_SIM_VERSION
record=$tree/.pai-install.json
# Raise when this stage must extract existing trees again (a changed extraction or post-install procedure).
layout=1
pai_quick() {
  grep -qs "\"sha256\": \"$PIN_ISAAC_SIM_ARCHIVE_SHA256\"" "$record" && grep -qs "\"layout\": $layout," "$record" \
    && as_installer -- "$tree/kit/python/bin/python3" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))'
}
pai_stage
install -d -m 0755 /opt/isaacsim
downloads=$PAI_INSTALLER_HOME/downloads
archive=$downloads/isaac-sim-$PIN_ISAAC_SIM_VERSION.zip
if [[ $PAI_MODE != repair ]] && pai_quick; then
  say "Isaac Sim $PIN_ISAAC_SIM_VERSION: the installed tree matches the pinned archive; kept"
  pai_progress 2 3 steps "kept"
else
  as_installer -- mkdir -p -m 0700 "$downloads"
  if ! pai_sha_ok "$archive" "$PIN_ISAAC_SIM_ARCHIVE_SHA256"; then
    # The archive, its extraction and a reserve must fit; a partial download resumes.
    pai_need_gb $((PIN_ISAAC_SIM_ARCHIVE_GB * 3)) "the Isaac Sim archive and its extraction"
    if [[ -n $SITE_ISAACSIM_ARCHIVE_MIRROR_S3_URI ]]; then
      say "Downloading Isaac Sim $PIN_ISAAC_SIM_VERSION from the team's mirror (the pinned digest applies)"
      as_installer AWS_DEFAULT_REGION="$PAI_REGION" -- aws s3 cp --only-show-errors "$SITE_ISAACSIM_ARCHIVE_MIRROR_S3_URI" "$archive" \
        || die "cannot read the Isaac Sim mirror $SITE_ISAACSIM_ARCHIVE_MIRROR_S3_URI with the desktop role"
      pai_sha_ok "$archive" "$PIN_ISAAC_SIM_ARCHIVE_SHA256" || { rm -f "$archive"; die "refusing to install: the mirrored Isaac Sim archive does not match the pinned SHA-256"; }
    else
      say "Downloading Isaac Sim $PIN_ISAAC_SIM_VERSION (about $PIN_ISAAC_SIM_ARCHIVE_GB GB)"
      pai_download "$PIN_ISAAC_SIM_ARCHIVE_URL" "$archive" "$PIN_ISAAC_SIM_ARCHIVE_SHA256"
    fi
  fi
  pai_progress 1 3 steps "archive verified"
  if [[ -e $tree ]]; then
    # An interrupted, older or repaired install: set it aside; running programs keep it.
    mv -T "$tree" "/opt/isaacsim/.old-$PIN_ISAAC_SIM_VERSION-$(date +%s)"
  fi
  pai_need_gb $((PIN_ISAAC_SIM_ARCHIVE_GB * 2)) "the Isaac Sim extraction"
  install -d -o "$PAI_INSTALLER" -g "$PAI_INSTALLER" -m 0755 "$tree"
  as_installer -- unzip -q -o "$archive" -d "$tree" || die "cannot extract the Isaac Sim archive"
  if [[ -f $tree/post_install.sh ]]; then
    as_installer -- bash "$tree/post_install.sh" >/dev/null 2>&1 || warn "Isaac Sim's post_install.sh reported an error"
  fi
  [[ -x $tree/kit/python/bin/python3 && -f $tree/isaac-sim.sh && -f $tree/python.sh ]] || die "the Isaac Sim archive does not have the expected layout"
  pai_tree_root "$tree"
  pai_progress 2 3 steps "extracted"
  printf '{"version": "%s", "sha256": "%s", "layout": %s, "run": "%s", "at": "%s"}\n' "$PIN_ISAAC_SIM_VERSION" \
    "$PIN_ISAAC_SIM_ARCHIVE_SHA256" "$layout" "$PAI_RUN_ID" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" | pai_put "$record" 0644
  # Isaac Lab's links went with the old tree (40-isaaclab.sh also compares this record).
  pai_py marker-del stages isaaclab
fi
# No archive stays behind once the tree is in place, of this version or of older ones.
as_installer -- find "$downloads" -maxdepth 1 -type f -name 'isaac-sim-*.zip' -delete 2>/dev/null || true
pai_switch /opt/isaacsim/current "$tree"
# The launcher: Kit's caches go to the caller's local cache folder (other applications keep theirs).
install -d -m 0755 /usr/local/lib/pai
pai_put /usr/local/lib/pai/launcher-env.sh 0644 <<'EOF'
# shellcheck shell=bash
pai_cache_dir() {
  local d="/var/cache/pai/$(id -un)"
  if [[ -d $d && ! -L $d && -O $d && $(stat -c %a "$d") == 700 ]]; then echo "$d"; return; fi
  d=/var/tmp/pai-cache-$(id -u)
  mkdir -m 0700 "$d" 2>/dev/null || true
  if [[ -d $d && ! -L $d && -O $d && $(stat -c %a "$d") == 700 ]]; then echo "$d"; fi
}
pai_c=$(pai_cache_dir)
if [[ -n $pai_c ]]; then export XDG_CACHE_HOME="$pai_c/xdg"; fi
unset pai_c
EOF
pai_put /usr/local/bin/isaacsim 0755 <<'EOF'
#!/bin/bash
# Isaac Sim (standalone) as the calling user. The first start shows NVIDIA's Omniverse licence to accept and builds
# the shader cache for this GPU and driver; that takes a while.
set -euo pipefail
. /usr/local/lib/pai/launcher-env.sh
exec /opt/isaacsim/current/isaac-sim.sh "$@"
EOF
pai_put /usr/share/applications/pai-isaacsim.desktop 0644 <<'EOF'
[Desktop Entry]
Type=Application
Name=Isaac Sim (PAI)
Comment=NVIDIA Isaac Sim, installed by the PAI desktop software
Exec=/usr/local/bin/isaacsim
Terminal=true
Categories=Development;Science;
EOF
# Keep the previous version (N-1); older trees, and set-aside ones, go once nothing runs from them.
pai_prune_trees /opt/isaacsim "$tree"
pai_progress 3 3 steps "installed"
pai_stage_done
