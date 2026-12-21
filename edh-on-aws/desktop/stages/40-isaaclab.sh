# shellcheck shell=bash
# s40-isaaclab (revision): Isaac Lab 3.0 as Isaac Lab's own image lays it out: a checkout at the pinned commit with
# _isaac_sim linked to the standalone Isaac Sim, and a venv on Kit's Python 3.12 made by uv from the committed
# uv.lock (--frozen --inexact, never the isaacsim extra). Built by pai-installer at its final path
# /opt/isaaclab/<version>-<revision>, then root-owned, switched in through /opt/isaaclab/current and handed to the
# desktop owner by s70-owner-trees. A separate working copy of Isaac Lab comes from pai-isaaclab-workspace.
# Isaac Lab's links live in the Isaac Sim tree (its pip_prebundle folders): the install record names the Isaac Sim
# install they were made in, and a newer Isaac Sim tree (a repair, say) makes this stage run again.
pai_enter
sim=/opt/isaacsim/$PIN_ISAAC_SIM_VERSION
kit_python=$sim/kit/python/bin/python3
tree=/opt/isaaclab/$PIN_ISAAC_LAB_VERSION-${PAI_STAGE_REV:0:8}
venv=$tree/.venv
sim_install() { if [[ -f $sim/.pai-install.json ]]; then sha256sum <"$sim/.pai-install.json" | cut -c1-16; fi; }
pai_quick() {
  [[ -f $tree/.pai-install.json && $(readlink /opt/isaaclab/current) == "$tree" ]] \
    && grep -qs "\"isaacsim_install\": \"$(sim_install)\"" "$tree/.pai-install.json" \
    && as_installer -- "$venv/bin/python" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))'
}
pai_stage
# Refuse before changing anything.
[[ $PIN_ISAAC_LAB_VERSION =~ ^v3\.0\.[0-9]+$ ]] || die "the Isaac Lab pin $PIN_ISAAC_LAB_VERSION is not a v3.0.x release"
as_installer -- "$kit_python" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' \
  || die "Isaac Sim's Python is not 3.12: this Isaac Lab release needs it"
if [[ " $PIN_ISAAC_LAB_EXTRAS " == *" teleop "* ]]; then
  compgen -G "$sim/kit/python/include/python3.12*/Python.h" >/dev/null || die "the teleop extra needs Python.h in Isaac Sim's Python"
fi
pai_need_gb 30 "the Isaac Lab environment"
install -d -m 0755 /opt/isaaclab
[[ ! -e $tree ]] || mv -T "$tree" "/opt/isaaclab/.old-$(basename "$tree")-$(date +%s)"
install -d -o "$PAI_INSTALLER" -g "$PAI_INSTALLER" -m 0755 "$tree"
uv_env=(UV_PYTHON="$kit_python" UV_PYTHON_PREFERENCE=only-system UV_CACHE_DIR="$tree/.uv-cache" UV_NO_PROGRESS=1
  UV_HTTP_RETRIES=12)
say "Cloning Isaac Lab $PIN_ISAAC_LAB_VERSION"
as_installer -- git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$PIN_ISAAC_LAB_VERSION" \
  "$PIN_ISAAC_LAB_REPOSITORY" "$tree" || die "cannot clone $PIN_ISAAC_LAB_REPOSITORY"
[[ $(as_installer -- git -C "$tree" rev-parse HEAD) == "$PIN_ISAAC_LAB_COMMIT" ]] \
  || die "Isaac Lab $PIN_ISAAC_LAB_VERSION is not at the pinned commit $PIN_ISAAC_LAB_COMMIT"
pinned=$(as_installer -- python3 -I -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["tool"]["isaaclab"]["versions"]["isaacsim"])' "$tree/pyproject.toml")
[[ $pinned == "$PIN_ISAAC_SIM_VERSION" ]] || die "Isaac Lab $PIN_ISAAC_LAB_VERSION pins Isaac Sim $pinned, this release installs $PIN_ISAAC_SIM_VERSION"
! compgen -G "$tree/source/*/config/extension.toml" >/dev/null || die "this Isaac Lab release declares extension apt packages, which the stage does not install yet"
as_installer -- ln -s "$sim" "$tree/_isaac_sim"
extras=()
for extra in $PIN_ISAAC_LAB_EXTRAS; do extras+=(--extra "$extra"); done
pai_progress 1 4 steps "checkout verified"
say "Creating the Isaac Lab environment on Isaac Sim's Python (uv sync --frozen --inexact; several GB)"
as_installer "${uv_env[@]}" -- /usr/local/bin/uv venv --quiet --seed "$venv" || die "uv cannot create the venv on Kit's Python"
as_installer "${uv_env[@]}" UV_PROJECT_ENVIRONMENT="$venv" -- bash -c 'cd "$1" && shift && exec /usr/local/bin/uv sync --frozen --inexact --no-dev "$@" --no-install-package imageio-ffmpeg' \
  _ "$tree" "${extras[@]}" || die "uv sync of Isaac Lab failed (see the lines above)"
pai_progress 2 4 steps "environment synced"
# Isaac Lab's own helper replaces Isaac Sim's prebundled copies of the packages it installs with links into this
# venv (as Isaac Lab's image does). It needs to write those pip_prebundle folders only; root takes them back.
mapfile -t prebundles < <(find "$sim" -xdev -type d -name pip_prebundle -prune)
(( ${#prebundles[@]} == 0 )) || chown -R "$PAI_INSTALLER:$PAI_INSTALLER" "${prebundles[@]}"
rc=0
as_installer VIRTUAL_ENV="$venv" -- "$venv/bin/isaaclab" -p -c \
  'from isaaclab.cli.commands.install import _repoint_prebundle_packages; _repoint_prebundle_packages()' || rc=$?
for dir in "${prebundles[@]}"; do pai_tree_root "$dir"; done
(( rc == 0 )) || die "Isaac Lab's prebundle re-pointing failed"
printf '%s\n' "$kit_python" | as_installer -- tee "$tree/.python-version" >/dev/null
printf '.python-version\n_isaac_sim\n.uv-cache/\n' | as_installer -- tee -a "$tree/.git/info/exclude" >/dev/null
rm -rf --one-file-system "$tree/.uv-cache"
# The venv must stand on Kit's Python and must not contain Isaac Sim's wheels.
! compgen -G "$venv/lib/python3.12/site-packages/isaacsim*.dist-info" >/dev/null || die "the venv contains Isaac Sim's wheels"
[[ $(readlink -f "$(sed -n 's/^home *= *//p' "$venv/pyvenv.cfg")") == "$(readlink -f "$sim/kit/python/bin")" ]] \
  || die "the venv does not stand on Isaac Sim's Python"
pai_tree_root "$tree"
pai_progress 3 4 steps "environment checked"
printf '%s %s %s %s %s\n' "$PIN_ISAAC_LAB_REPOSITORY" "$PIN_ISAAC_LAB_COMMIT" "$PIN_ISAAC_LAB_VERSION" "$sim" \
  "$PIN_ISAAC_LAB_EXTRAS" | pai_put "$tree/.pai-workspace" 0644
printf '{"version": "%s", "commit": "%s", "isaacsim": "%s", "isaacsim_install": "%s", "rev": "%s", "run": "%s"}\n' \
  "$PIN_ISAAC_LAB_VERSION" "$PIN_ISAAC_LAB_COMMIT" "$PIN_ISAAC_SIM_VERSION" "$(sim_install)" "$PAI_STAGE_REV" "$PAI_RUN_ID" \
  | pai_put "$tree/.pai-install.json" 0644
pai_switch /opt/isaaclab/current "$tree"
for name in isaaclab isaaclab-python; do
  option=''
  [[ $name == isaaclab-python ]] && option=' -p'
  pai_put "/usr/local/bin/$name" 0755 <<EOF
#!/bin/bash
set -euo pipefail
. /usr/local/lib/pai/launcher-env.sh
export VIRTUAL_ENV=/opt/isaaclab/current/.venv
# Isaac Lab 3.0 launcher (the venv's console script, what `uv run isaaclab` runs); isaaclab.sh is deprecated.
exec /opt/isaaclab/current/.venv/bin/isaaclab$option "\$@"
EOF
done
pai_put /usr/local/bin/pai-isaaclab-workspace 0755 <<'EOF'
#!/bin/bash
# pai-isaaclab-workspace DIR: your own Isaac Lab working copy at the shared pinned commit, with its own venv on Isaac
# Sim's Python. It runs as you and never changes /opt.
set -euo pipefail
# No whitespace: Isaac Sim's python.sh, which the isaaclab launcher runs, splits paths with spaces.
[[ $# -eq 1 && $1 != -* && $1 != *[[:space:]]* && ! -e $1 ]] || { echo "usage: pai-isaaclab-workspace NEW_DIR (no spaces)" >&2; exit 2; }
read -r repo commit tag sim extras </opt/isaaclab/current/.pai-workspace
git -c advice.detachedHead=false clone --branch "$tag" "$repo" "$1"
[[ $(git -C "$1" rev-parse HEAD) == "$commit" ]] || { echo "pai-isaaclab-workspace: $tag is not at $commit" >&2; exit 1; }
ln -s "$sim" "$1/_isaac_sim"
echo "$sim/kit/python/bin/python3" >"$1/.python-version"
printf '.python-version\n_isaac_sim\n' >>"$1/.git/info/exclude"
export UV_PYTHON="$sim/kit/python/bin/python3" UV_PYTHON_PREFERENCE=only-system
cd "$1"
uv venv --seed .venv
args=()
for extra in $extras; do args+=(--extra "$extra"); done
uv sync --frozen --inexact --no-dev "${args[@]}" --no-install-package imageio-ffmpeg
echo "Ready. Run: cd $1 && VIRTUAL_ENV=$1/.venv .venv/bin/isaaclab -p <script>"
echo "Before any later uv sync here: export UV_PYTHON=$UV_PYTHON UV_PYTHON_PREFERENCE=only-system"
EOF
pai_prune_trees /opt/isaaclab "$tree"
pai_progress 4 4 steps "installed"
pai_stage_done
