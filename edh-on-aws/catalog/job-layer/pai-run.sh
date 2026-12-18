#!/bin/sh
# pai-run: the ENTRYPOINT of a PAI catalog job image (the job layer, edh-on-aws/catalog/job-layer/README.md).
#
# `pai edh admin catalog images` renders this template into /usr/local/lib/pai/pai-run: it fills in the image
# key's Python and the base image's original ENTRYPOINT (the two markers below). Do not edit an image's copy.
# POSIX sh only; every step that starts a program is an exec, so the program keeps this process.
#
# - Without PAI_RUN_CONTRACT (SageMaker, a plain docker run, any other tool) the original ENTRYPOINT runs at
#   once with the same arguments: the image behaves exactly as before the layer.
# - With it, pai_run.py starts in the first Python that works: the image key's Python, then python3 on PATH, then
#   /usr/bin/python3, always isolated (-I), so PYTHONPATH and PYTHONHOME of the image cannot change it.
# - When no Python works, it prints PAI_RUN_DEGRADED and runs the original ENTRYPOINT: the job still runs,
#   without the run contract.
# - `pai-run --self-test` (as the only argument) checks the Python, the S3 client and the original ENTRYPOINT.

PAI_RUN_DIR=/usr/local/lib/pai
PAI_RUN_KEY_PYTHON='@@PYTHON@@'

pai_run_original() {
@@ORIGINAL@@
}

pai_run_python() {
  for pai_run_candidate in "$PAI_RUN_KEY_PYTHON" python3 /usr/bin/python3; do
    [ -n "$pai_run_candidate" ] || continue
    if "$pai_run_candidate" -I -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 8) else 1)' \
        >/dev/null 2>&1; then
      PAI_RUN_PYTHON=$pai_run_candidate
      return 0
    fi
  done
  return 1
}

if [ "$#" -eq 1 ] && [ "$1" = "--self-test" ]; then
  if pai_run_python; then
    exec "$PAI_RUN_PYTHON" -I "$PAI_RUN_DIR/pai_run.py" --self-test
  fi
  echo "PAI_RUN_SELFTEST python fail no usable Python 3.8 or later (tried: $PAI_RUN_KEY_PYTHON python3 /usr/bin/python3)"
  echo "PAI_RUN_SELFTEST result fail"
  exit 1
fi
if [ -z "${PAI_RUN_CONTRACT:-}" ] || [ -n "${PAI_RUN_ACTIVE:-}" ]; then
  pai_run_original "$@"
fi
if pai_run_python; then
  exec "$PAI_RUN_PYTHON" -I "$PAI_RUN_DIR/pai_run.py" --run -- "$@"
fi
echo "PAI_RUN_DEGRADED no usable python" >&2
pai_run_original "$@"
