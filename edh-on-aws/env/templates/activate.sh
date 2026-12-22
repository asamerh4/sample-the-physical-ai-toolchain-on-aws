# shellcheck shell=sh
# Use PAI @PAI_VERSION@ without environment modules (POSIX sh, bash or zsh):
#
#   . @PAI_ROOT@/@PAI_VERSION@/activate      this version
#   . @PAI_ROOT@/current/activate            the default version
#
# Written by `pai edh env sync` (Physical AI Toolchain). Do not edit; sync again. The environment for this desktop's
# platform (<ID><VERSION_ID>-<machine> from /etc/os-release, or conda-<machine>) is chosen here.
pai_root='@PAI_ROOT@'
pai_version='@PAI_VERSION@'
pai_env="${PAI_ENV_NAME:-pai}"
pai_os_release="${PAI_OS_RELEASE:-/etc/os-release}"
# shellcheck disable=SC1090
pai_os_id=$(. "$pai_os_release" 2>/dev/null && printf '%s' "${ID:-}")
# shellcheck disable=SC1090
pai_os_ver=$(. "$pai_os_release" 2>/dev/null && printf '%s' "${VERSION_ID:-}")
case "$(uname -m)" in
    x86_64 | amd64) pai_machine=x86_64 ;;
    aarch64 | arm64) pai_machine=aarch64 ;;
    *) pai_machine=$(uname -m) ;;
esac
# An environment counts once its manifest exists: `pai edh env sync` writes the manifest last.
pai_prefix="$pai_root/$pai_version/$pai_os_id$pai_os_ver-$pai_machine"
if [ ! -f "$pai_prefix/manifest.json" ] && [ -f "$pai_root/$pai_version/conda-$pai_machine/manifest.json" ]; then
    pai_prefix="$pai_root/$pai_version/conda-$pai_machine"
fi
if [ -f "$pai_prefix/manifest.json" ] && [ -x "$pai_prefix/envs/$pai_env/bin/python" ]; then
    VIRTUAL_ENV="$pai_prefix/envs/$pai_env"
    PATH="$VIRTUAL_ENV/bin:$PATH"
    PAI_ENV_ROOT="$pai_root"
    PAI_ENV_VERSION="$pai_version"
    PAI_ENV_PREFIX="$pai_prefix"
    export VIRTUAL_ENV PATH PAI_ENV_ROOT PAI_ENV_VERSION PAI_ENV_PREFIX
else
    printf 'pai %s (%s) is not installed for %s%s-%s. Ask a PAI maintainer to run "pai edh env sync" on such a desktop.\n' \
        "$pai_version" "$pai_env" "$pai_os_id" "$pai_os_ver" "$pai_machine" >&2
fi
unset pai_root pai_version pai_env pai_os_release pai_os_id pai_os_ver pai_machine pai_prefix
