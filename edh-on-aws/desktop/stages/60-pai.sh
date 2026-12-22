# shellcheck shell=bash
# s60-pai (revision): the pai CLI from the repository and commit that the site file names (part of this stage's
# revision; a caller can never choose a commit), into /opt/pai/cli/<commit>-<revision>: a venv on Ubuntu's
# Python 3.12 with the dependencies of the hashed lock edh-on-aws/desktop/pai-cli.requirements.txt of that commit
# and an editable install of the root-owned source tree. Built by pai-installer at its final path, then root-owned,
# switched in through /opt/pai/cli/current, with the shim /usr/local/bin/pai and an environment module.
# The source comes from a git fetch of the commit (a public repository: no credentials, ever), or, for a private
# fork, from the source archive that the team's CI made of that commit (git archive) and staged in S3: read with
# the desktop role, and used only with its pinned SHA-256 and the commit id that git archive records in it. Both
# the archive's location and its digest are part of this stage's revision.
pai_enter
tree=/opt/pai/cli/${SITE_PAI_CLI_COMMIT:0:12}-${PAI_STAGE_REV:0:8}
pai_quick() {
  [[ -f $tree/.pai-install.json && $(readlink /opt/pai/cli/current) == "$tree" ]] \
    && as_installer -- "$tree/venv/bin/pai" --version >/dev/null 2>&1
}
pai_stage
install -d -m 0755 /opt/pai /opt/pai/cli /opt/pai/modulefiles /opt/pai/modulefiles/pai
[[ ! -e $tree ]] || mv -T "$tree" "/opt/pai/cli/.old-$(basename "$tree")-$(date +%s)"
install -d -o "$PAI_INSTALLER" -g "$PAI_INSTALLER" -m 0755 "$tree"
uv_env=(UV_PYTHON_PREFERENCE=only-system UV_CACHE_DIR="$tree/.uv-cache" UV_NO_PROGRESS=1)
pai_need_gb 4 "the pai CLI source and its environment"
if [[ -n $SITE_PAI_CLI_ARTIFACT_S3_URI ]]; then
  archive=$PAI_INSTALLER_HOME/downloads/pai-cli-$SITE_PAI_CLI_COMMIT.tar.gz
  say "Reading the pai CLI source archive of commit $SITE_PAI_CLI_COMMIT from $SITE_PAI_CLI_ARTIFACT_S3_URI"
  as_installer -- mkdir -p -m 0700 "$PAI_INSTALLER_HOME/downloads"
  as_installer AWS_DEFAULT_REGION="$PAI_REGION" -- aws s3 cp --only-show-errors "$SITE_PAI_CLI_ARTIFACT_S3_URI" "$archive" \
    || die "cannot read the pai CLI archive $SITE_PAI_CLI_ARTIFACT_S3_URI with the desktop role (desktop read policy, bundle step OP-I3)"
  pai_sha_ok "$archive" "$SITE_PAI_CLI_ARTIFACT_SHA256" \
    || { as_installer -- rm -f "$archive"; die "refusing to install: the pai CLI archive does not match the pinned SHA-256"; }
  made_from=$(as_installer -- python3 -I -c 'import sys, tarfile; print(tarfile.open(sys.argv[1]).pax_headers.get("comment", ""))' "$archive" || true)
  [[ $made_from == "$SITE_PAI_CLI_COMMIT" ]] \
    || { as_installer -- rm -f "$archive"; die "refusing to install: the pai CLI archive was not made by git archive from commit $SITE_PAI_CLI_COMMIT"; }
  as_installer -- mkdir -m 0755 "$tree/src"
  as_installer -- tar -xzf "$archive" -C "$tree/src" --no-same-owner --no-same-permissions || die "cannot extract the pai CLI archive"
  as_installer -- rm -f "$archive"
  source_of="$SITE_PAI_CLI_ARTIFACT_S3_URI"
else
  say "Fetching the pai CLI at commit $SITE_PAI_CLI_COMMIT"
  as_installer -- git init --quiet "$tree/src"
  as_installer -- git -C "$tree/src" fetch --quiet --depth 1 "$SITE_PAI_CLI_REPOSITORY" "$SITE_PAI_CLI_COMMIT" \
    || die "cannot fetch commit $SITE_PAI_CLI_COMMIT from $SITE_PAI_CLI_REPOSITORY"
  # Large data files that the repository keeps in Git LFS stay pointer files: the pai CLI never needs them, and a
  # fork's LFS store may not hold them at all (the checkout then fails with a smudge error).
  as_installer GIT_LFS_SKIP_SMUDGE=1 -- git -C "$tree/src" -c advice.detachedHead=false -c filter.lfs.smudge= \
    -c filter.lfs.process= -c filter.lfs.required=false checkout --quiet FETCH_HEAD
  [[ $(as_installer -- git -C "$tree/src" rev-parse HEAD) == "$SITE_PAI_CLI_COMMIT" ]] || die "the checkout is not at $SITE_PAI_CLI_COMMIT"
  source_of="$SITE_PAI_CLI_REPOSITORY"
fi
lock=$tree/src/edh-on-aws/desktop/pai-cli.requirements.txt
[[ -f $lock ]] || die "commit $SITE_PAI_CLI_COMMIT has no hashed lock edh-on-aws/desktop/pai-cli.requirements.txt"
as_installer "${uv_env[@]}" -- /usr/local/bin/uv venv --quiet --python /usr/bin/python3.12 "$tree/venv"
as_installer "${uv_env[@]}" -- /usr/local/bin/uv pip install --quiet --python "$tree/venv/bin/python" \
  --require-hashes --no-deps -r "$lock" || die "the pai CLI's locked dependencies did not install"
as_installer "${uv_env[@]}" -- /usr/local/bin/uv pip install --quiet --python "$tree/venv/bin/python" \
  --no-deps --no-build-isolation -e "$tree/src" || die "the pai CLI did not install"
rm -rf --one-file-system "$tree/.uv-cache"
pai_tree_root "$tree"
version=$(as_installer -- "$tree/venv/bin/pai" --version 2>&1) || die "pai --version fails: $version"
printf '{"repository": "%s", "source": "%s", "commit": "%s", "rev": "%s", "version": "%s"}\n' "$SITE_PAI_CLI_REPOSITORY" \
  "$source_of" "$SITE_PAI_CLI_COMMIT" "$PAI_STAGE_REV" "${version##* }" | pai_put "$tree/.pai-install.json" 0644
pai_switch /opt/pai/cli/current "$tree"
pai_put /usr/local/bin/pai 0755 <<'EOF'
#!/bin/sh
exec /opt/pai/cli/current/venv/bin/pai "$@"
EOF
module=$(basename "$tree")
pai_put "/opt/pai/modulefiles/pai/$module" 0644 <<EOF
#%Module1.0
module-whatis "pai CLI $module (PAI desktop software)"
prepend-path PATH $tree/venv/bin
EOF
pai_put /opt/pai/modulefiles/pai/.version 0644 <<EOF
#%Module1.0
set ModulesVersion "$module"
EOF
# The module path is decided now, not at every login: /apps is a network mount and must never slow a login.
paths=/opt/pai/modulefiles
if timeout 5 test -d /apps/pai/modulefiles; then paths+=:/apps/pai/modulefiles; fi
pai_put /etc/profile.d/z90-pai-modules.sh 0644 <<EOF
case ":\${MODULEPATH:-}:" in *":/opt/pai/modulefiles:"*) ;; *) MODULEPATH="\${MODULEPATH:+\$MODULEPATH:}$paths"; export MODULEPATH ;; esac
EOF
for old in /opt/pai/modulefiles/pai/*; do
  [[ -e /opt/pai/cli/$(basename "$old") ]] || rm -f "$old"
done
pai_prune_trees /opt/pai/cli "$tree"
say "pai CLI: ${version##* } from $source_of at $SITE_PAI_CLI_COMMIT"
pai_stage_done
