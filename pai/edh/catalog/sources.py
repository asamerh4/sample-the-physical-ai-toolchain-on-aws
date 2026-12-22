"""Where the catalog lives: the search path for the lock and for team overlays, and reading source directories.

The lock (``catalog.lock.json``) is found in this order; the first that is set wins:

1. an explicit path (``--lock``, or the ``path`` argument of ``load_lock``);
2. ``PAI_EDH_CATALOG_LOCK``;
3. ``edh.catalog.lock`` in ``config.json`` (a team's effective lock; relative to the folder of ``config.json``);
4. ``edh-on-aws/catalog/catalog.lock.json`` in the checkout (the built-in catalog).

Team overlays (directories with an ``overlay.yaml``) come from ``--overlay`` flags, else from
``PAI_EDH_CATALOG_OVERLAYS`` (separated by ``os.pathsep``), else from ``edh.catalog.overlays``. They are compiled
on top of the built-in sources in the order given.

A catalog directory holds ``catalog.yaml`` (built-in) or ``overlay.yaml`` (overlay), ``entries/<id>.yaml`` and
``pipelines/<id>.yaml``. Any other ``.yaml`` or ``.yml`` file in it is an error, so that a misplaced entry is
never silently ignored.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from pai.edh.catalog import canonical
from pai.edh.catalog.errors import Finding, LockError

BUILTIN_RELATIVE = Path("edh-on-aws") / "catalog"
LOCK_NAME = "catalog.lock.json"
SCHEMA_DIR = "schema"
ENV_LOCK = "PAI_EDH_CATALOG_LOCK"
ENV_OVERLAYS = "PAI_EDH_CATALOG_OVERLAYS"
ENTRIES_DIR = "entries"
PIPELINES_DIR = "pipelines"
# Folders of the built-in catalog that hold no sources (examples are compiled only when named as an overlay).
_NOT_SOURCES = {"schema", "examples", "job-layer"}


def repo_root() -> Path | None:
    """The checkout that holds ``config.json`` (``pai.config``), or the folder above ``pai/`` when it has the
    built-in catalog; None outside a checkout."""
    try:
        from pai import config as pai_config  # walks up to the repository's config.json

        return Path(pai_config.REPO_ROOT)
    except (FileNotFoundError, ImportError):
        pass
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / BUILTIN_RELATIVE / "catalog.yaml").is_file():
            return parent
    return None


def version_tuple(text) -> tuple:
    try:
        return tuple(int(p) for p in str(text).split(".")[:3])
    except ValueError:
        return (0, 0, 0)


def cli_version() -> str:
    """The installed PAI CLI version, else the checkout's pyproject version, else ``0.0.0`` (unknown)."""
    try:
        from importlib.metadata import version

        return version("aws-physical-ai-toolchain")
    except Exception:  # noqa: BLE001 - not installed (a plain checkout on PYTHONPATH)
        pass
    root = repo_root()
    if root is not None and (root / "pyproject.toml").is_file():
        import re

        match = re.search(r'(?m)^version\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"', (root / "pyproject.toml").read_text())
        if match:
            return match.group(1)
    return "0.0.0"


def builtin_dir(root: Path | None = None) -> Path:
    root = root or repo_root()
    if root is None:
        raise LockError("cannot find the PAI checkout (config.json); run from within the repository",
                        hint="The job catalog is read from the checkout, not from the installed package.")
    return Path(root) / BUILTIN_RELATIVE


def schema_dir(root: Path | None = None) -> Path:
    return builtin_dir(root) / SCHEMA_DIR


def _snake(key: str) -> str:
    out = []
    for i, char in enumerate(key):
        if char.isupper() and i and (key[i - 1].islower() or key[i - 1].isdigit()):
            out.append("_")
        out.append(char.lower())
    return "".join(out)


@dataclass(frozen=True)
class CatalogSettings:
    """The ``edh.catalog`` block of ``config.json`` (all optional) and the environment overrides.

    ``lock``: the team's effective lock. ``overlays``: overlay directories for ``compile``. ``required``: entry ids
    that ``pai edh doctor`` must find ready. ``skipped``: per entry and backend, why the deployment skipped it, as
    written by ``pai edh init --refresh`` (``{"<id>": {"batch": "needs-image"}}``).
    """

    lock: Path | None = None
    overlays: tuple = ()
    required: tuple = ()
    skipped: dict = field(default_factory=dict)
    config_dir: Path | None = None


def _paths(value, base: Path | None) -> tuple:
    if value in (None, "", [], ()):
        return ()
    items = value if isinstance(value, (list, tuple)) else str(value).split(os.pathsep)
    out = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        path = Path(os.path.expanduser(text))
        if not path.is_absolute() and base is not None:
            path = base / path
        out.append(path)
    return tuple(out)


def catalog_settings(config: Mapping | None = None, environ: Mapping | None = None,
                     config_dir: Path | str | None = None) -> CatalogSettings:
    """Resolve the catalog settings from ``config`` (default: the repository's ``config.json``) and ``environ``."""
    env = os.environ if environ is None else environ
    if config is None:
        try:
            from pai import config as pai_config

            config = pai_config.load()
            config_dir = config_dir or Path(pai_config.CONFIG_PATH).parent
        except (FileNotFoundError, ValueError, ImportError):
            config = {}
    base = Path(config_dir) if config_dir is not None else None
    edh = config.get("edh") if isinstance(config, Mapping) else None
    block = {}
    if isinstance(edh, Mapping) and isinstance(edh.get("catalog"), Mapping):
        block = {_snake(str(k)): v for k, v in edh["catalog"].items() if not str(k).startswith("_")}
    lock = None
    if env.get(ENV_LOCK):
        lock = Path(os.path.expanduser(env[ENV_LOCK]))
    elif isinstance(block.get("lock"), str) and block["lock"].strip():
        lock = Path(os.path.expanduser(block["lock"].strip()))  # one path, never split on os.pathsep
        if not lock.is_absolute() and base is not None:
            lock = base / lock
    overlays = _paths(env.get(ENV_OVERLAYS), None) if env.get(ENV_OVERLAYS) else _paths(block.get("overlays"), base)
    required = tuple(str(x) for x in (block.get("required") or ()) if str(x).strip())
    skipped = block.get("skipped") if isinstance(block.get("skipped"), Mapping) else {}
    return CatalogSettings(lock=lock, overlays=overlays, required=required, skipped=dict(skipped), config_dir=base)


def lock_candidates(path: Path | str | None = None, settings: CatalogSettings | None = None,
                    environ: Mapping | None = None, root: Path | None = None) -> list:
    """``[(path, why)]`` in search order (only the ones that are set)."""
    out = []
    if path:
        out.append((Path(os.path.expanduser(str(path))), "the path you gave"))
        return out
    settings = settings or catalog_settings(environ=environ)
    env = os.environ if environ is None else environ
    if env.get(ENV_LOCK):
        out.append((Path(os.path.expanduser(env[ENV_LOCK])), ENV_LOCK))
    elif settings.lock is not None:
        out.append((settings.lock, "edh.catalog.lock in config.json"))
    try:
        out.append((builtin_dir(root) / LOCK_NAME, "the built-in catalog of this checkout"))
    except LockError:
        pass
    return out


def find_lock(path: Path | str | None = None, settings: CatalogSettings | None = None,
              environ: Mapping | None = None, root: Path | None = None) -> Path:
    """The lock to read: the first candidate that is set. An explicitly configured lock that does not exist is an
    error (it never falls back silently to the built-in catalog)."""
    candidates = lock_candidates(path, settings, environ, root)
    if not candidates:
        raise LockError("no job catalog lock found: run from within the PAI checkout")
    first, why = candidates[0]
    if first.is_file():
        return first
    builtin = why == "the built-in catalog of this checkout"
    hint = ("Compile it: pai edh catalog compile" if builtin
            else f"Compile the team lock: pai edh catalog compile --overlay <overlay dir> --out {first}")
    raise LockError(f"the job catalog lock {first} ({why}) does not exist", hint=hint)


# ------------------------------------------------------------------------------------------------ reading sources

@dataclass
class SourceDoc:
    """One parsed source file."""

    path: Path
    rel: str           # the path shown in findings and written to the lock's ``sources``
    kind: str          # Catalog, Overlay, Workload, Pipeline
    data: dict
    lines: dict
    layer: str         # builtin or overlay
    sha256: str = ""

    def line(self, pointer: str) -> int | None:
        """The line of ``pointer`` or of its nearest ancestor that the file defines."""
        while True:
            if pointer in self.lines:
                return self.lines[pointer]
            if not pointer:
                return None
            pointer = pointer.rsplit("/", 1)[0]

    def defines(self, pointer: str) -> bool:
        """Whether the file itself sets ``pointer`` or an ancestor of it (other than the document root)."""
        while pointer:
            if pointer in self.lines:
                return True
            pointer = pointer.rsplit("/", 1)[0]
        return False


@dataclass
class Layer:
    """A built-in catalog directory or a team overlay directory."""

    directory: Path
    layer: str                  # builtin or overlay
    label: str                  # how its files are named in findings and in the lock
    head: SourceDoc | None      # catalog.yaml or overlay.yaml
    entries: list = field(default_factory=list)
    pipelines: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    broken: set = field(default_factory=set)   # ids (file stems) of sources that could not be read


def display_path(path: Path, root: Path | None, label: str | None = None, base: Path | None = None) -> str:
    """A repository-relative path, or ``<label>/<path inside the layer>`` for a directory outside the checkout."""
    path = Path(path).resolve()
    if root is not None:
        try:
            return path.relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            pass
    if base is not None:
        try:
            return f"{label or Path(base).name}/{path.relative_to(Path(base).resolve()).as_posix()}"
        except ValueError:
            pass
    return path.name


def _expected_kind(relative: Path, layer: str) -> str | None:
    parts = relative.parts
    if len(parts) == 1:
        return {"catalog.yaml": "Catalog" if layer == "builtin" else None,
                "overlay.yaml": "Overlay" if layer == "overlay" else None}.get(parts[0])
    if len(parts) == 2 and parts[0] == ENTRIES_DIR:
        return "Workload"
    if len(parts) == 2 and parts[0] == PIPELINES_DIR:
        return "Pipeline"
    return None


def read_layer(directory: Path | str, *, layer: str, root: Path | None = None, label: str | None = None) -> Layer:
    """Parse every source file of a catalog directory (strict YAML). Problems become findings; nothing raises."""
    from pai.edh.catalog import yamlstrict  # PyYAML is needed only here

    directory = Path(directory)
    label = label or directory.name
    result = Layer(directory=directory, layer=layer, label=label, head=None)
    head_name = "catalog.yaml" if layer == "builtin" else "overlay.yaml"
    if not directory.is_dir():
        result.findings.append(Finding(str(directory), "layout", f"{directory} is not a directory"))
        return result
    if not (directory / head_name).is_file():
        result.findings.append(Finding(display_path(directory, root, label, directory), "layout",
                                       f"{head_name} is missing in {directory}"))
    files = []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if not path.is_file() or path.suffix not in (".yaml", ".yml"):
            continue
        if layer == "builtin" and relative.parts[0] in _NOT_SOURCES:
            continue
        files.append((path, relative))
    for path, relative in files:
        rel = display_path(path, root, label, directory)
        if path.suffix == ".yml":
            result.findings.append(Finding(rel, "layout", "catalog sources use the .yaml extension"))
            continue
        expected = _expected_kind(relative, layer)
        if expected is None:
            result.findings.append(Finding(rel, "layout", f"unexpected catalog source: entries go in {ENTRIES_DIR}/<id>.yaml, "
                                                          f"pipelines in {PIPELINES_DIR}/<id>.yaml"))
            continue
        try:
            data, lines = yamlstrict.load_file(path, rel)
        except yamlstrict.YamlSourceError as exc:
            result.findings.append(Finding(rel, "yaml", exc.detail, line=exc.line))
            result.broken.add(path.stem)
            continue
        kind = data.get("kind")
        if kind != expected:
            result.findings.append(Finding(rel, "layout", f"kind must be {expected} in this file (found {kind!r})",
                                           "/kind", lines.get("/kind")))
            result.broken.add(path.stem)
            continue
        doc = SourceDoc(path=path, rel=rel, kind=kind, data=data, lines=lines, layer=layer,
                        sha256=canonical.file_sha256(path))
        if expected in ("Workload", "Pipeline"):
            stem = path.stem
            if data.get("id") != stem:
                result.findings.append(Finding(rel, "ids", f"the file name must be the id: {data.get('id')!r} belongs in "
                                                           f"{relative.parts[0]}/{data.get('id')}.yaml", "/id",
                                               lines.get("/id")))
                result.broken.add(stem)
                continue
            (result.entries if expected == "Workload" else result.pipelines).append(doc)
        else:
            result.head = doc
    return result
