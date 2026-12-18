# shellcheck shell=sh
# z90-pai-modules.sh for /etc/profile.d: make the PAI environment modules visible in every login shell.
#
# For EDH desktop images (copy it to /etc/profile.d/), or for one user (append it to ~/.bashrc).
# It only extends MODULEPATH; `module load pai` then picks the default version that `pai edh env sync` set.
# The z90 prefix sorts it after the profile scripts of Environment Modules and Lmod.
pai_modules_dir="${PAI_ENV_ROOT:-/apps/pai}/modulefiles"
if [ -d "$pai_modules_dir" ]; then
    case ":${MODULEPATH:-}:" in
        *":$pai_modules_dir:"*) ;;
        *) MODULEPATH="${MODULEPATH:+$MODULEPATH:}$pai_modules_dir"; export MODULEPATH ;;
    esac
fi
unset pai_modules_dir
