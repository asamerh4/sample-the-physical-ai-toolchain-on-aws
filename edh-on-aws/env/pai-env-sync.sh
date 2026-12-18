#!/usr/bin/env bash
#
# Install this checkout's pai CLI and PAI Python environments into the shared EDH tree /apps/pai/<version>, with
# environment modules (`module load pai`), in one command. For a PAI maintainer on an EDH desktop, as an ordinary
# user with write access to /apps/pai (an EDH administrator creates it once; see README.md). Never run it as root.
#
# Usage:
#   edh-on-aws/env/pai-env-sync.sh [options of `pai edh env sync`]     for example: --dry-run, --env pai-arena
#
# It needs Python 3.10 or newer with the venv module ($PAI_PYTHON, or the first of python3.12, python3.11,
# python3.10, python3), and pip access to PyPI (or $PIP_INDEX_URL). When the pai CLI is already installed, run
# `pai edh env sync` directly instead.

set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
if [[ "$(id -u)" -eq 0 ]]; then
    echo "error: run this as a PAI maintainer, not as root" >&2
    exit 2
fi

python_ok() {
    "$1" -c 'import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

py=""
for candidate in ${PAI_PYTHON:-} python3.12 python3.11 python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && python_ok "$candidate"; then
        py="$(command -v "$candidate")"
        break
    fi
done
if [[ -z "$py" ]]; then
    echo "error: no Python 3.10 or newer with venv on this desktop. Install one (Amazon Linux 2023: dnf install" \
         "python3.11; Ubuntu 22.04: apt install python3.10-venv), or set PAI_PYTHON." >&2
    exit 2
fi

boot="$(mktemp -d "${TMPDIR:-/tmp}/pai-env-boot.XXXXXX")"
trap 'rm -rf "$boot"' EXIT
"$py" -m venv "$boot/venv"
"$boot/venv/bin/python" -m pip install --quiet --disable-pip-version-check "click>=8.1" "boto3>=1.34"

status=0
PYTHONPATH="$repo" "$boot/venv/bin/python" -m pai edh env sync --source "$repo" --python "$py" "$@" || status=$?
exit "$status"
