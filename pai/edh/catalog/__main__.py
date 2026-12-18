"""Maintainer entry point: ``python -m pai.edh.catalog compile|validate`` (the same code as ``pai edh catalog``).

    python -m pai.edh.catalog compile [--overlay DIR]... [--out FILE] [--check] [--json]
    python -m pai.edh.catalog validate [--overlay DIR]... [--json]

``compile`` writes the lock (default: ``edh-on-aws/catalog/catalog.lock.json``, or ``<last overlay>/catalog.lock.json``
with overlays). ``--check`` writes nothing and exits 9 when the lock on disk is stale. Exit codes: 0 ok, 2 usage,
9 findings or a stale lock.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pai.edh.catalog import compiler
from pai.edh.catalog.errors import EXIT_CHECKS_FAILED, EXIT_USAGE, CatalogError
from pai.edh.catalog.sources import LOCK_NAME, builtin_dir, catalog_settings, repo_root


def _default_out(overlays) -> Path:
    return (Path(overlays[-1]) if overlays else builtin_dir()) / LOCK_NAME


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pai.edh.catalog", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("compile", "validate"):
        command = sub.add_parser(name)
        command.add_argument("--overlay", action="append", default=None, metavar="DIR")
        command.add_argument("--json", action="store_true")
        if name == "compile":
            command.add_argument("--out", metavar="FILE")
            command.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        overlays = args.overlay if args.overlay is not None else list(catalog_settings().overlays)
        out = Path(args.out) if getattr(args, "out", None) else _default_out(overlays)
        previous = compiler.read_previous(out)
        result = compiler.compile_catalog(overlays=overlays, root=repo_root(), previous=previous)
    except CatalogError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return exc.exit_code
    stale = False
    wrote = None
    if result.ok and args.command == "compile":
        if args.check:
            stale = not compiler.is_current(result.lock, out)
        else:
            wrote = str(compiler.write_lock(result.lock, out))
    code = 0 if result.ok and not stale else EXIT_CHECKS_FAILED
    if args.json:
        print(json.dumps({"ok": code == 0, "findings": [f.as_dict() for f in result.findings], "stale": stale,
                          "written": wrote, "catalog_digest": (result.lock or {}).get("catalog_digest")}, indent=2))
    else:
        for finding in result.findings:
            print(("error: " if finding.severity == "error" else "warning: ") + finding.text(), file=sys.stderr)
        if stale:
            print(f"error: {out} is stale: run python -m pai.edh.catalog compile and commit the lock", file=sys.stderr)
        elif wrote:
            print(f"wrote {wrote} ({result.lock['catalog_digest']})")
        elif result.ok:
            print("ok" + (f": {out} is current" if args.command == "compile" else ""))
    return code


if __name__ == "__main__":  # pragma: no cover
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.exit(EXIT_USAGE)
