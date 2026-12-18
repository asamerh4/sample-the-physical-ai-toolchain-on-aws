"""`pai edh env`: the pai CLI and PAI Python environments in EDH's shared ``/apps``, with environment modules.

``sync`` is run by a PAI maintainer on an EDH desktop, as an ordinary user with write access to ``/apps/pai`` (an
EDH administrator creates that folder once). It installs the commit of this checkout as one immutable version:

    /apps/pai/<version>/src/                  the repository at that commit (git archive), shared by all platforms
    /apps/pai/<version>/<platform>/envs/<env> a Python environment per platform, for example
                                              ubuntu22.04-x86_64, or conda-x86_64 when built on a conda Python
    /apps/pai/<version>/<platform>/manifest.json   written last: the environment counts as installed from then on
    /apps/pai/<version>/activate              for desktops without environment modules
    /apps/pai/modulefiles/<module>/<version>  Tcl modulefiles (Environment Modules and Lmod)
    /apps/pai/current, modulefiles/<module>/.version   the default version

The ``pai`` environment installs the copied repository in editable mode, so ``pai`` finds its own repository
files and its ``config.json``. Into that copy, ``sync`` writes the cluster's non-secret EDH settings (cluster id,
portal URL, TLS pin or CA bundle, Region) from the maintainer's own settings, so that users only run
``module load pai`` and ``pai edh login``. User names, tokens and AWS profiles are never written.

The default version moves to a new version once it is installed for every platform synced before, so that no
desktop platform is left without the default. ``--prune`` removes versions beyond the newest two (N and N-1) and the
default. ``status`` shows versions, platforms and the default, and checks this desktop with ``--verify``.

Nothing is downloaded except Python packages (pip, from PyPI or ``PIP_INDEX_URL``) and, with ``--conda``, the
conda-forge Python. Environment specs live in ``edh-on-aws/env/environments.json``.
"""

from __future__ import annotations

import getpass
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import click

DEFAULT_ROOT = "/apps/pai"
ENV_ROOT = "PAI_ENV_ROOT"
SPEC_SCHEMA = "pai-env-spec/1"
MANIFEST_SCHEMA = "pai-env/1"
SOURCE_SCHEMA = "pai-env-source/1"
SOURCE_MARKER = ".pai-source.json"
INCOMPLETE_MARKER = ".pai-incomplete"
PLATFORMS_FILE = "platforms.json"
LOCK_FILE = ".sync.lock"
KEEP_VERSIONS = 2
RESERVED_NAMES = frozenset({"containers", "modulefiles", "current", PLATFORMS_FILE, LOCK_FILE})
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")
PLATFORM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENV_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
ROOT_RE = re.compile(r"^/[A-Za-z0-9._/+-]*$")
DESCRIPTION_RE = re.compile(r"^[A-Za-z0-9 .,:()/'_-]{1,120}$")
ARG_RE = re.compile(r"^(?:--?[A-Za-z][A-Za-z0-9-]*|\{src\}(?:/[A-Za-z0-9._-]+)*|[A-Za-z0-9][A-Za-z0-9._\[\],<>=!~-]*)$")
PIP_RE = re.compile(r"^pip(?:\s*(?:==|>=|<=|~=|!=|<|>)\s*[0-9][0-9.]*)?(?:\s*,\s*(?:==|>=|<=|~=|!=|<|>)\s*[0-9][0-9.]*)*$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
PIN_RE = re.compile(r"^[0-9a-f]{64}$")


class EnvError(Exception):
    """A failure with its exit code (pai.edh.output codes) and an optional hint."""

    def __init__(self, code: int, message: str, hint: str | None = None):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def _usage(message: str, hint: str | None = None) -> EnvError:
    return EnvError(2, message, hint)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def repo_dir() -> Path:
    try:
        from pai.config import REPO_ROOT
    except FileNotFoundError:
        REPO_ROOT = Path(__file__).resolve().parents[2]
    return Path(REPO_ROOT)


def env_dir_of(source: Path) -> Path:
    return source / "edh-on-aws" / "env"


# ----------------------------------------------------------------------------------------------- spec

def load_spec(path: Path) -> dict:
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _usage(f"cannot read the environment spec {path}: {exc}") from None
    if not isinstance(spec, dict) or spec.get("schema") != SPEC_SCHEMA:
        raise _usage(f"{path}: expected schema {SPEC_SCHEMA}")
    envs = spec.get("environments")
    if not isinstance(envs, dict) or not envs:
        raise _usage(f"{path}: no environments")
    modules = set()
    for name, env in envs.items():
        if not ENV_NAME_RE.match(name) or not isinstance(env, dict):
            raise _usage(f"{path}: invalid environment {name!r}")
        module = env.get("module", name)
        if not ENV_NAME_RE.match(module) or module in modules:
            raise _usage(f"{path}: invalid or duplicate module name for {name}")
        modules.add(module)
        if not DESCRIPTION_RE.match(str(env.get("description", ""))):
            raise _usage(f"{path}: {name}: description must be 1 to 120 plain characters")
        install = env.get("install")
        if not isinstance(install, list) or not install or not all(isinstance(a, str) and ARG_RE.match(a)
                                                                   for a in install):
            raise _usage(f"{path}: {name}: install must be a list of pip arguments")
        check = env.get("check")
        if not isinstance(check, list) or not check or not all(isinstance(a, str) and ARG_RE.match(a) for a in check):
            raise _usage(f"{path}: {name}: check must be a command list")
    if not any(env.get("default") for env in envs.values()):
        raise _usage(f"{path}: no environment is marked default")
    if not PIP_RE.match(str(spec.get("pip") or "pip")):
        raise _usage(f"{path}: pip must be a requirement on pip, for example pip>=23.1")
    return spec


def _version_tuple(text: str) -> tuple:
    parts = re.findall(r"\d+", str(text))
    return tuple(int(p) for p in parts[:3])


# ----------------------------------------------------------------------------------------------- platform

def read_os_release(path: str = "/etc/os-release") -> dict:
    values = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                key, sep, value = line.strip().partition("=")
                if sep and key:
                    values[key] = value.strip().strip('"').strip("'")
    except OSError:
        return {}
    return values


def machine_arch(machine: str | None = None) -> str:
    value = (machine or platform.machine() or "").lower()
    return {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(value, value)


def platform_tag(os_release: Mapping, machine: str | None = None) -> str:
    """``<ID><VERSION_ID>-<machine>``, computed exactly as the modulefile and the activate script do."""
    ident, version = os_release.get("ID", ""), os_release.get("VERSION_ID", "")
    if not re.match(r"^[A-Za-z0-9._-]+$", ident or "") or not re.match(r"^[A-Za-z0-9._-]*$", version or ""):
        raise _usage("cannot tell this desktop's platform from /etc/os-release",
                     hint="Run sync on an EDH Linux desktop, or pass --conda to build a conda-<machine> environment.")
    tag = f"{ident}{version}-{machine_arch(machine)}"
    if not PLATFORM_RE.match(tag):
        raise _usage(f"unsupported platform tag {tag!r}")
    return tag


# ----------------------------------------------------------------------------------------------- commands

class Runner:
    """Runs the install commands. In text mode their output streams to stderr; in JSON mode it is captured."""

    def __init__(self, run: Callable = subprocess.run, capture: bool = False, echo: Callable | None = None):
        self._run, self.capture = run, capture
        self._echo = echo or (lambda line: click.echo(line, err=True))

    def __call__(self, argv: Sequence, *, env: Mapping | None = None, what: str, capture: bool | None = None,
                 timeout: int = 3600) -> subprocess.CompletedProcess:
        argv = [str(a) for a in argv]
        keep = self.capture if capture is None else capture
        self._echo(f"+ {shlex.join(argv)}")
        kwargs: dict = {"env": dict(env) if env is not None else None, "timeout": timeout, "text": True}
        if keep:
            kwargs["capture_output"] = True
        else:
            kwargs["stdout"] = sys.stderr.fileno() if _has_fileno(sys.stderr) else None
        try:
            result = self._run(argv, **kwargs)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EnvError(5, f"{what} failed: {exc}") from None
        if result.returncode != 0:
            tail = " | ".join(((getattr(result, "stderr", None) or getattr(result, "stdout", None) or "")
                               .strip().splitlines())[-3:])
            raise EnvError(5, f"{what} failed with exit code {result.returncode}" + (f": {tail}" if tail else ""))
        return result


def _has_fileno(stream) -> bool:
    try:
        stream.fileno()
        return True
    except (AttributeError, OSError, ValueError):
        return False


def git(source: Path, *args: str, binary: bool = False) -> Any:
    try:
        result = subprocess.run(["git", "-C", str(source), *args], capture_output=True, text=not binary, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _usage(f"git is needed to export {source}: {exc}") from None
    if result.returncode != 0:
        message = result.stderr if not binary else result.stderr.decode("utf-8", "replace")
        raise _usage(f"git {' '.join(args[:2])} failed in {source}: {message.strip()[:300]}")
    return result.stdout


def source_commit(source: Path, allow_dirty: bool = False) -> str:
    if (source / SOURCE_MARKER).is_file():
        raise _usage(f"{source} is a synced copy, not a git checkout",
                     hint="Run sync from a PAI git checkout (git clone, then edh-on-aws/env/pai-env-sync.sh), "
                          "or pass --source <checkout>.")
    try:
        commit = git(source, "rev-parse", "HEAD").strip()
    except EnvError as err:
        raise _usage(err.message, hint="Run sync from a PAI git checkout, or pass --source <checkout>.") from None
    if not COMMIT_RE.match(commit):
        raise _usage(f"{source} is not a git checkout with a commit")
    if not allow_dirty and git(source, "status", "--porcelain", "--untracked-files=no").strip():
        raise _usage(f"{source} has uncommitted changes",
                     hint="Commit them first: a synced version is exactly one commit, so it can be rebuilt anywhere.")
    return commit


def export_tree(source: Path, commit: str, dest: Path) -> None:
    """Extract ``git archive`` of ``commit`` into ``dest`` (refusing absolute or escaping member paths)."""
    data = git(source, "archive", "--format=tar", commit, binary=True)
    dest_resolved = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar.getmembers():
            target = (dest / member.name).resolve()
            if member.name.startswith("/") or (target != dest_resolved and dest_resolved not in target.parents):
                raise EnvError(5, f"refusing archive member {member.name!r}")
            if member.issym() or member.islnk():
                link = (target.parent / member.linkname).resolve()
                if member.linkname.startswith("/") or (link != dest_resolved and dest_resolved not in link.parents):
                    raise EnvError(5, f"refusing archive link {member.name!r}")
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:  # Python before the extraction filters; members were checked above
            tar.extractall(dest)  # nosec B202


# ----------------------------------------------------------------------------------------------- python

def find_python(candidates: Sequence[str], minimum: str, run: Callable = subprocess.run,
                which: Callable = shutil.which) -> tuple:
    """(path, version) of the first candidate that is at least ``minimum`` and has venv and ensurepip."""
    probe = "import sys, venv, ensurepip; print('%d.%d.%d' % sys.version_info[:3])"
    tried = []
    for name in candidates:
        path = name if os.path.isabs(name) else which(name)
        if not path:
            continue
        try:
            out = run([path, "-c", probe], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            continue
        version = (out.stdout or "").strip()
        tried.append(f"{path} {version or 'without venv'}")
        if out.returncode == 0 and _version_tuple(version) >= _version_tuple(minimum):
            return path, version
    raise _usage(f"no Python {minimum} or newer with venv found ({'; '.join(tried) or 'none on PATH'})",
                 hint="Install one (Amazon Linux 2023: python3.11; Ubuntu 22.04: python3.10-venv), pass --python, "
                      "or pass --conda with a conda or mamba executable.")


# ----------------------------------------------------------------------------------------------- files

def _atomic_write(path: Path, text: str, mode: int = 0o664) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _atomic_link(target: str, link: Path) -> None:
    tmp = link.with_name(f".{link.name}.{os.getpid()}.lnk")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(target, tmp)
    os.replace(tmp, link)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _check_value(name: str, value: str, regex: re.Pattern) -> str:
    if not isinstance(value, str) or not regex.match(value):
        raise _usage(f"invalid {name} {value!r}")
    return value


def render_modulefile(template: str, *, root: str, version: str, env_name: str, module: str,
                      description: str) -> str:
    values = {"@PAI_ROOT@": _check_value("root", root, ROOT_RE),
              "@PAI_VERSION@": _check_value("version", version, VERSION_RE),
              "@PAI_ENV@": _check_value("environment", env_name, ENV_NAME_RE),
              "@PAI_MODULE@": _check_value("module", module, ENV_NAME_RE),
              "@PAI_DESCRIPTION@": _check_value("description", description, DESCRIPTION_RE)}
    for key, value in values.items():
        template = template.replace(key, value)
    if "@PAI_" in template:
        raise EnvError(5, "the modulefile template has an unknown placeholder")
    return template


def render_activate(template: str, *, root: str, version: str) -> str:
    text = (template.replace("@PAI_ROOT@", _check_value("root", root, ROOT_RE))
            .replace("@PAI_VERSION@", _check_value("version", version, VERSION_RE)))
    if "@PAI_" in text:
        raise EnvError(5, "the activate template has an unknown placeholder")
    return text


def version_file(version: str) -> str:
    """The `.version` file both Environment Modules and Lmod read for the default version."""
    return f'#%Module1.0\nset ModulesVersion "{_check_value("version", version, VERSION_RE)}"\n'


def edh_block(settings, write_dir: Path, final_dir: Path | None = None) -> dict:
    """Non-secret EDH settings for the shared copy of config.json (never the user, a token or a profile).

    A CA bundle is copied into ``write_dir``; config.json names it under ``final_dir`` (where it ends up).
    """
    if settings is None:
        return {}
    block = {}
    if getattr(settings, "cluster_id", None):
        block["clusterId"] = settings.cluster_id
    if getattr(settings, "endpoint", None):
        block["endpoint"] = settings.endpoint
    pin = getattr(settings, "tls_pin_sha256", None)
    if pin and PIN_RE.match(str(pin)):
        block["tlsPinSha256"] = pin
    bundle = getattr(settings, "ca_bundle", None)
    if bundle:
        try:
            text = Path(os.path.expanduser(bundle)).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise _usage(f"cannot read the CA bundle {bundle}: {exc}") from None
        if "-----BEGIN CERTIFICATE-----" not in text or "PRIVATE KEY" in text:
            raise _usage(f"{bundle} is not a CA bundle (PEM certificates only)")
        _atomic_write(write_dir / "edh-ca-bundle.pem", text, 0o664)
        block["caBundle"] = str((final_dir or write_dir) / "edh-ca-bundle.pem")
    return block


def write_shared_config(src: Path, block: Mapping, region: str | None) -> None:
    path = src / "config.json"
    config = _read_json(path)
    if not isinstance(config, dict):
        raise EnvError(5, f"{path} is not a JSON object")
    if block:
        current = config.get("edh") if isinstance(config.get("edh"), dict) else {}
        config["edh"] = {**current, **dict(block)}
        if region:
            config["edh"]["region"] = region
    if region:
        aws = config.get("aws") if isinstance(config.get("aws"), dict) else {}
        config["aws"] = {**aws, "region": region}
    _atomic_write(path, json.dumps(config, indent=2) + "\n", 0o664)


def _chmod_tree(path: Path) -> None:
    """Group-writable for the maintainers (setgid folders keep their group), read-only for everybody else."""
    for folder, dirs, files in os.walk(path):
        os.chmod(folder, 0o2775)
        for name in files:
            target = os.path.join(folder, name)
            if not os.path.islink(target):
                mode = os.stat(target).st_mode
                os.chmod(target, 0o775 if mode & 0o111 else 0o664)


# ----------------------------------------------------------------------------------------------- layout

def installed_versions(root: Path) -> list:
    """Synced versions under ``root``, oldest first: {version, commit, created_at, platforms}."""
    rows = []
    if not root.is_dir():
        return rows
    for folder in root.iterdir():
        if not folder.is_dir() or folder.is_symlink() or not VERSION_RE.match(folder.name):
            continue
        marker = _read_json(folder / "src" / SOURCE_MARKER)
        if not isinstance(marker, dict):
            continue
        platforms = sorted(p.name for p in folder.iterdir()
                           if p.is_dir() and (p / "manifest.json").is_file() and p.name != "src")
        rows.append({"version": folder.name, "commit": marker.get("commit"), "created_at": marker.get("created_at"),
                     "platforms": platforms})
    return sorted(rows, key=lambda r: (str(r.get("created_at") or ""), r["version"]))


def known_platforms(root: Path) -> list:
    data = _read_json(root / PLATFORMS_FILE)
    return sorted(p for p in (data.get("platforms") if isinstance(data, dict) else []) or []
                  if isinstance(p, str) and PLATFORM_RE.match(p))


def remember_platform(root: Path, tag: str) -> list:
    platforms = sorted(set(known_platforms(root)) | {tag})
    _atomic_write(root / PLATFORMS_FILE, json.dumps({"platforms": platforms}, indent=2) + "\n")
    return platforms


def default_version(root: Path) -> str | None:
    link = root / "current"
    if link.is_symlink():
        target = os.readlink(link)
        if VERSION_RE.match(target):
            return target
    return None


def set_default(root: Path, version: str, modules: Iterable[str]) -> None:
    for module in modules:
        folder = root / "modulefiles" / module
        if (folder / version).is_file():
            _atomic_write(folder / ".version", version_file(version))
    _atomic_link(version, root / "current")


def covers_all(row: Mapping, platforms: Iterable[str]) -> bool:
    """True when ``row`` is installed for every known platform (a conda build covers its machine type)."""
    have = set(row.get("platforms") or [])
    for tag in platforms:
        machine = tag.rsplit("-", 1)[-1]
        if tag not in have and f"conda-{machine}" not in have:
            return False
    return True


def prune_plan(versions: Sequence[Mapping], default: str | None, keep: int = KEEP_VERSIONS) -> list:
    """Versions to remove: everything but the newest ``keep`` and the default."""
    names = [v["version"] for v in versions]
    kept = set(names[-keep:]) | ({default} if default else set())
    return [n for n in names if n not in kept]


@contextmanager
def sync_lock(root: Path):
    import fcntl  # POSIX only; `pai edh env` runs on EDH Linux desktops

    path = root / LOCK_FILE
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
    try:
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise EnvError(8, f"another `pai edh env sync` holds {path}", hint="Wait for it to finish.") from None
        yield
    finally:
        os.close(fd)


# ----------------------------------------------------------------------------------------------- sync

class SyncPlan:
    """What a sync will do; built first so that --dry-run shows exactly that."""

    def __init__(self, **values):
        self.__dict__.update(values)

    def public(self) -> dict:
        keys = ("root", "version", "commit", "platform", "python", "python_version", "conda", "environments",
                "modules", "source_present", "platform_present", "set_default", "edh_settings", "region", "prune")
        return {k: getattr(self, k, None) for k in keys}


def build_plan(*, root: Path, source: Path, version: str | None, platform_override: str | None,
               python: str | None, conda: str | None, env_names: Sequence[str], spec: Mapping,
               set_default_flag: bool | None, settings, region: str | None, prune: bool,
               run: Callable, which: Callable) -> SyncPlan:
    from pai import __version__

    if not str(root).startswith("/") or not ROOT_RE.match(str(root)):
        raise _usage(f"--root must be an absolute path of plain characters, got {root}")
    if not root.is_dir():
        raise _usage(f"{root} does not exist",
                     hint=f"An EDH administrator creates it once, writable by the PAI maintainers' group, for example: "
                          f"sudo install -d -m 2775 -g pai-image-owners {root}")
    if not os.access(root, os.W_OK | os.X_OK):
        raise _usage(f"you cannot write to {root}",
                     hint="Ask an EDH administrator to add you to the group that owns it (for example pai-image-owners).")
    commit = source_commit(source)
    version = version or f"{__version__}-{commit[:7]}"
    _check_value("version", version, VERSION_RE)
    if version in RESERVED_NAMES:
        raise _usage(f"{version!r} is reserved under {root}; choose another --version")
    envs = spec["environments"]
    names = list(env_names) or [n for n, e in envs.items() if e.get("default")]
    unknown = [n for n in names if n not in envs]
    if unknown:
        raise _usage(f"unknown environment(s): {', '.join(unknown)} (known: {', '.join(envs)})")
    if not any(envs[n].get("default") for n in names):
        names = [n for n, e in envs.items() if e.get("default")] + names
    py_spec = spec.get("python") or {}
    if conda:
        conda_path = conda if os.path.isabs(conda) else which(conda)
        if not conda_path:
            raise _usage(f"cannot find {conda}")
        python_path, python_version = None, str(py_spec.get("conda_python") or "3.11")
        tag = platform_override or f"conda-{machine_arch()}"
    else:
        conda_path = None
        candidates = [python] if python else list(py_spec.get("candidates") or ["python3"])
        python_path, python_version = find_python(candidates, str(py_spec.get("minimum") or "3.10"), run, which)
        tag = platform_override or platform_tag(read_os_release())
    _check_value("platform", tag, PLATFORM_RE)
    for name in names:
        below = envs[name].get("python_below")
        if below and _version_tuple(python_version) >= _version_tuple(below):
            raise _usage(f"environment {name} needs Python below {below}; this Python is {python_version}")
    version_dir = root / version
    marker = _read_json(version_dir / "src" / SOURCE_MARKER)
    if isinstance(marker, dict) and marker.get("commit") != commit:
        raise EnvError(8, f"version {version} was synced from commit {str(marker.get('commit'))[:12]}, "
                          f"not {commit[:12]}", hint="Pass another --version.")
    platform_dir = version_dir / tag
    block = {}
    if settings is not None:
        block = {k: v for k, v in {"clusterId": getattr(settings, "cluster_id", None),
                                   "endpoint": getattr(settings, "endpoint", None),
                                   "tlsPinSha256": "set" if getattr(settings, "tls_pin_sha256", None) else None,
                                   "caBundle": "copied" if getattr(settings, "ca_bundle", None) else None}.items() if v}
    return SyncPlan(root=str(root), version=version, commit=commit, platform=tag, python=python_path,
                    python_version=python_version, conda=conda_path, environments=names,
                    modules=[envs[n].get("module", n) for n in names], source=source,
                    source_present=isinstance(marker, dict),
                    platform_present=(platform_dir / "manifest.json").is_file(), set_default=set_default_flag,
                    edh_settings=block, region=region, prune=prune, settings=settings)


def _templates(source: Path) -> tuple:
    folder = env_dir_of(source) / "templates"
    try:
        return ((folder / "modulefile.tcl").read_text(encoding="utf-8"),
                (folder / "activate.sh").read_text(encoding="utf-8"))
    except OSError as exc:
        raise EnvError(5, f"cannot read the templates in {folder}: {exc}") from None


def install_source(plan: SyncPlan) -> Path:
    """Create <root>/<version>/src once (staged, then renamed into place)."""
    version_dir = Path(plan.root) / plan.version
    src = version_dir / "src"
    if plan.source_present:
        return src
    version_dir.mkdir(mode=0o2775, exist_ok=True)
    staging = version_dir / f".src-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(mode=0o2775)
    try:
        export_tree(plan.source, plan.commit, staging)
        write_shared_config(staging, edh_block(plan.settings, staging, src), plan.region)
        _atomic_write(staging / SOURCE_MARKER, json.dumps(
            {"schema": SOURCE_SCHEMA, "version": plan.version, "commit": plan.commit, "created_at": _now(),
             "created_by": getpass.getuser()}, indent=2) + "\n")
        _chmod_tree(staging)
        os.rename(staging, src)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return src


def build_environment(plan: SyncPlan, name: str, env_spec: Mapping, *, platform_dir: Path, src: Path,
                      pip_requirement: str, constraints: Path | None, runner: Runner) -> dict:
    env_dir = platform_dir / "envs" / name
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    if plan.conda:
        runner([plan.conda, "create", "--yes", "--quiet", "--prefix", env_dir, "--override-channels",
                "-c", "conda-forge", f"python={plan.python_version}", "pip"], what=f"conda create ({name})")
    else:
        runner([plan.python, "-m", "venv", env_dir], what=f"python -m venv ({name})")
    python = env_dir / "bin" / "python"
    pip = [python, "-m", "pip", "--disable-pip-version-check", "--no-input"]
    clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    runner(pip + ["install", "--quiet", pip_requirement], env=clean_env, what=f"pip upgrade ({name})")
    args = [a.replace("{src}", str(src)) for a in env_spec["install"]]
    extra = ["--constraint", str(constraints)] if constraints else []
    runner(pip + ["install"] + extra + args, env=clean_env, what=f"pip install ({name})")
    check_env = dict(clean_env, PATH=f"{env_dir / 'bin'}{os.pathsep}{clean_env.get('PATH', '')}")
    check = [str(env_dir / "bin" / env_spec["check"][0])] + list(env_spec["check"][1:])
    runner(check, env=check_env, what=f"check ({' '.join(env_spec['check'])})", capture=True, timeout=300)
    frozen = runner(pip + ["freeze", "--exclude-editable"], env=clean_env, what=f"pip freeze ({name})",
                    capture=True).stdout or ""
    _atomic_write(env_dir / "pai-freeze.txt", frozen if frozen.endswith("\n") or not frozen else frozen + "\n")
    version_out = runner([python, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"], env=clean_env,
                         what=f"python version ({name})", capture=True).stdout.strip()
    return {"name": name, "module": env_spec.get("module", name), "prefix": str(env_dir), "python": version_out,
            "freeze": str(env_dir / "pai-freeze.txt"),
            "freeze_sha256": hashlib.sha256(frozen.encode("utf-8")).hexdigest()}


def install_platform(plan: SyncPlan, spec: Mapping, src: Path, constraints: Path | None, runner: Runner) -> dict:
    platform_dir = Path(plan.root) / plan.version / plan.platform
    if platform_dir.exists():
        if not (platform_dir / INCOMPLETE_MARKER).exists():
            raise EnvError(8, f"{platform_dir} exists without a manifest and was not left by `pai edh env sync`",
                           hint="Check its content, remove it, then sync again.")
        shutil.rmtree(platform_dir)  # an interrupted earlier sync of this version and platform
    platform_dir.mkdir(mode=0o2775)
    (platform_dir / INCOMPLETE_MARKER).write_text(_now() + "\n", encoding="utf-8")
    envs = [build_environment(plan, name, spec["environments"][name], platform_dir=platform_dir, src=src,
                              pip_requirement=str(spec.get("pip") or "pip>=23.1"), constraints=constraints,
                              runner=runner) for name in plan.environments]
    os_release = read_os_release()
    manifest = {"schema": MANIFEST_SCHEMA, "version": plan.version, "platform": plan.platform, "commit": plan.commit,
                "source": str(src), "python": plan.python or f"conda python {plan.python_version}",
                "environments": envs, "os": os_release.get("PRETTY_NAME") or platform.platform(),
                "created_at": _now(), "created_by": getpass.getuser()}
    _atomic_write(platform_dir / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    (platform_dir / INCOMPLETE_MARKER).unlink()
    return manifest


def write_modules(plan: SyncPlan, spec: Mapping, source: Path) -> list:
    modulefile, activate = _templates(source)
    root = Path(plan.root)
    _atomic_write(root / plan.version / "activate", render_activate(activate, root=plan.root, version=plan.version))
    written = []
    for name in plan.environments:
        env = spec["environments"][name]
        module = env.get("module", name)
        folder = root / "modulefiles" / module
        folder.mkdir(parents=True, exist_ok=True, mode=0o2775)
        _atomic_write(folder / plan.version, render_modulefile(modulefile, root=plan.root, version=plan.version,
                                                               env_name=name, module=module,
                                                               description=env["description"]))
        written.append(str(folder / plan.version))
    return written


def remove_version(root: Path, version: str) -> None:
    folder = root / version
    if not (folder / "src" / SOURCE_MARKER).is_file():
        raise EnvError(5, f"{folder} is not a synced version; not removing it")
    for modules in (root / "modulefiles").glob("*"):
        target = modules / version
        if target.is_file():
            target.unlink()
    trash = root / f".removing-{version}-{os.getpid()}"
    os.rename(folder, trash)
    shutil.rmtree(trash)


# ----------------------------------------------------------------------------------------------- CLI glue

def _json_mode(ctx, as_json: bool) -> bool:
    from pai.edh.output import resolve_format

    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    return resolve_format(bool(as_json or obj.get("json"))) == "json"


def _root(option: Path | None) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(option or os.environ.get(ENV_ROOT) or DEFAULT_ROOT))))


def _fail(ctx, command: str, json_mode: bool, err: EnvError, data: Any = None) -> None:
    from pai.edh.credentials import redact
    from pai.edh.output import EXIT_NAMES, emit

    if json_mode:
        error = {"code": EXIT_NAMES.get(err.code, "edh-error"), "exit": err.code, "message": err.message}
        if err.hint:
            error["hint"] = err.hint
        emit(data, "json", command=command, error=error, ok=False)
    else:
        click.secho(f"error: {redact(err.message)}", fg="red", err=True)
        if err.hint:
            click.echo(redact(err.hint), err=True)
    ctx.exit(err.code)


def _ok(command: str, json_mode: bool, data: Any, lines: Sequence[str], warnings: Sequence[str] = ()) -> None:
    from pai.edh.credentials import redact
    from pai.edh.output import emit

    if json_mode:
        emit(data, "json", command=command, warnings=list(warnings))
        return
    for line in lines:
        click.echo(redact(line))
    for warning in warnings:
        click.secho(f"warning: {redact(warning)}", fg="yellow", err=True)


def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def _maintainer_settings(obj: Mapping, skip: bool):
    if skip:
        return None, []
    if obj.get("settings") is not None:
        return obj["settings"], []
    try:
        from pai.edh.config import load_settings

        return load_settings(cluster_id=obj.get("cluster_id")), []
    except (ValueError, OSError) as exc:
        return None, [f"EDH settings not copied into the shared config ({exc})"]


def _explicit_region(obj: Mapping, option: str | None) -> str | None:
    if option:
        return option
    try:
        from pai import config as pai_config

        configured = pai_config.get("edh.region")
    except (FileNotFoundError, ValueError):
        configured = None
    if configured:
        return str(configured)
    if "imds_region" in obj:
        return obj["imds_region"]
    from pai.edh.cmd_container import imds_region

    return imds_region()


@click.group(name="env")
def env():
    """The pai CLI and PAI Python environments in EDH's shared /apps, with environment modules.

    \b
    Users, on any EDH desktop: module load pai           (or: . /apps/pai/current/activate)
    PAI maintainers:           pai edh env sync          on one desktop of each platform
                              pai edh env status
    """


@env.command(name="sync")
@click.option("--root", type=click.Path(file_okay=False, path_type=Path), default=None,
              help=f"Shared install root (default ${ENV_ROOT} or {DEFAULT_ROOT}).")
@click.option("--version", "version", default=None, help="Version name (default <pai version>-<short commit>).")
@click.option("--source", type=click.Path(file_okay=False, exists=True, path_type=Path), default=None,
              help="The checkout to install (default: the one this pai runs from).")
@click.option("--python", "python", default=None, help="Python 3.10+ to build the environments with.")
@click.option("--conda", default=None, metavar="EXE",
              help="Build on a conda-forge Python with this conda or mamba (one conda-<machine> build serves "
                   "every Linux platform).")
@click.option("--env", "env_names", multiple=True, help="Environment from environments.json (repeatable; default: "
                                                        "the default ones).")
@click.option("--constraints", type=click.Path(dir_okay=False, exists=True, path_type=Path), default=None,
              help="pip constraints file, for example an earlier pai-freeze.txt to rebuild the same packages.")
@click.option("--set-default/--no-set-default", "set_default_flag", default=None,
              help="Make this the default version now (default: once every known platform has it).")
@click.option("--region", default=None, help="AWS Region for the shared config (default: this desktop's Region).")
@click.option("--no-edh-settings", is_flag=True, help="Do not copy your EDH settings into the shared config.")
@click.option("--prune", is_flag=True, help="Remove versions beyond the newest two and the default.")
@click.option("--yes", is_flag=True, help="Do not ask before --prune removes versions.")
@click.option("--platform", "platform_override", default=None, hidden=True)
@click.option("--dry-run", is_flag=True, help="Show the plan; change nothing.")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON document (envelope pai.edh/v1).")
@click.pass_context
def sync_cmd(ctx, root, version, source, python, conda, env_names, constraints, set_default_flag, region,
             no_edh_settings, prune, yes, platform_override, dry_run, as_json):
    """Install this checkout's pai CLI and PAI Python environments into the shared /apps tree."""
    json_mode = _json_mode(ctx, as_json)
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    run = obj.get("runner") or subprocess.run
    which = obj.get("which") or shutil.which
    warnings: list = []
    try:
        if os.geteuid() == 0 and not obj.get("allow_root"):
            raise _usage("run `pai edh env sync` as a PAI maintainer, not as root",
                         hint="Files on the shared /apps must belong to the maintainers' group, not to root.")
        source_dir = (source or repo_dir()).resolve()
        spec = load_spec(env_dir_of(source_dir) / "environments.json")
        settings, notes = _maintainer_settings(obj, no_edh_settings)
        warnings += notes
        root_dir = _root(root)
        plan = build_plan(root=root_dir, source=source_dir, version=version, platform_override=platform_override,
                          python=python, conda=conda, env_names=env_names, spec=spec,
                          set_default_flag=set_default_flag, settings=settings,
                          region=_explicit_region(obj, region), prune=prune, run=run, which=which)
        if not plan.edh_settings and not no_edh_settings:
            warnings.append("no EDH cluster id or portal URL in your settings: users of this version set "
                            "PAI_EDH_ENDPOINT and PAI_EDH_CLUSTER themselves")
        if dry_run:
            data = dict(plan.public(), dry_run=True)
            lines = [f"root:         {plan.root}", f"version:      {plan.version} (commit {plan.commit[:12]})",
                     f"platform:     {plan.platform}" + (" (already installed)" if plan.platform_present else ""),
                     f"python:       {plan.python or plan.conda} {plan.python_version}",
                     f"environments: {', '.join(plan.environments)}",
                     f"edh settings: {', '.join(sorted(plan.edh_settings)) or 'none'}",
                     "dry run: nothing was changed"]
            _ok("env.sync", json_mode, data, lines, warnings)
            return
        setgid = bool(root_dir.stat().st_mode & 0o2000)
        if not setgid:
            warnings.append(f"{root_dir} has no setgid bit: other maintainers may not be able to sync further "
                            "platforms (an EDH administrator runs chmod 2775 on it)")
        old_umask = os.umask(0o002 if setgid else 0o022)
        try:
            with sync_lock(root_dir):
                runner = Runner(run, capture=json_mode)
                src = install_source(plan)
                status = "present"
                manifest = None
                if not plan.platform_present:
                    manifest = install_platform(plan, spec, src, constraints, runner)
                    status = "installed"
                modules = write_modules(plan, spec, source_dir)
                platforms = remember_platform(root_dir, plan.platform)
                rows = {r["version"]: r for r in installed_versions(root_dir)}
                current = default_version(root_dir)
                make_default = set_default_flag
                if make_default is None:
                    make_default = covers_all(rows.get(plan.version, {}), platforms)
                    if not make_default:
                        missing = [p for p in platforms if not covers_all(rows.get(plan.version, {}), [p])]
                        warnings.append(f"the default stays {current or 'unset'} until {plan.version} is synced on: "
                                        f"{', '.join(missing)}")
                if make_default:
                    set_default(root_dir, plan.version, plan.modules)
                    current = plan.version
                removed = []
                if prune:
                    doomed = prune_plan(installed_versions(root_dir), current)
                    if doomed and not yes:
                        if json_mode or not _interactive():
                            raise _usage("--prune removes versions: re-run with --yes",
                                         hint=f"It would remove: {', '.join(doomed)}")
                        if not click.confirm(f"Remove {', '.join(doomed)} from {root_dir}? Desktops still using them "
                                             "lose them.", default=False, err=True):
                            raise EnvError(1, "aborted; nothing was removed")
                    for name in doomed:
                        remove_version(root_dir, name)
                        removed.append(name)
        finally:
            os.umask(old_umask)
    except EnvError as err:
        _fail(ctx, "env.sync", json_mode, err)
        return
    data = {"root": plan.root, "version": plan.version, "commit": plan.commit, "platform": plan.platform,
            "status": status, "default": current, "modules": modules, "platforms": platforms, "removed": removed,
            "environments": (manifest or {}).get("environments", [])}
    lines = [f"{status}: pai {plan.version} for {plan.platform} in {plan.root}/{plan.version}",
             f"default version: {current or 'not set'}"]
    if removed:
        lines.append(f"removed: {', '.join(removed)}")
    lines += ["", "Users, on any EDH desktop:",
              f"  module use {plan.root}/modulefiles && module load pai      (or: . {plan.root}/current/activate)",
              "  pai edh login"]
    _ok("env.sync", json_mode, data, lines, warnings)


@env.command(name="status")
@click.option("--root", type=click.Path(file_okay=False, path_type=Path), default=None,
              help=f"Shared install root (default ${ENV_ROOT} or {DEFAULT_ROOT}).")
@click.option("--verify", is_flag=True, help="Run each environment's check for this desktop; exit 9 when one fails.")
@click.option("--platform", "platform_override", default=None, hidden=True)
@click.option("--json", "as_json", is_flag=True, help="Print one JSON document (envelope pai.edh/v1).")
@click.pass_context
def status_cmd(ctx, root, verify, platform_override, as_json):
    """Show the synced versions, their platforms and the default, and whether this desktop is covered."""
    json_mode = _json_mode(ctx, as_json)
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    run = obj.get("runner") or subprocess.run
    root_dir = _root(root)
    warnings: list = []
    if not root_dir.is_dir():
        data = {"root": str(root_dir), "exists": False, "versions": []}
        _ok("env.status", json_mode, data, [f"{root_dir} does not exist yet.",
                                            "An EDH administrator creates it once; then a PAI maintainer runs "
                                            "`pai edh env sync` (see edh-on-aws/env/README.md)."])
        return
    try:
        tag = platform_override or platform_tag(read_os_release())
    except EnvError:
        tag = None
    versions = installed_versions(root_dir)
    platforms = known_platforms(root_dir)
    current = default_version(root_dir)
    for row in versions:
        row["default"] = row["version"] == current
        row["complete"] = covers_all(row, platforms)
        row["modules"] = sorted(p.parent.name for p in (root_dir / "modulefiles").glob(f"*/{row['version']}"))
    checkout = {}
    marker = _read_json(repo_dir() / SOURCE_MARKER)
    if isinstance(marker, dict):  # this pai runs from a synced version
        checkout = {"commit": marker.get("commit"), "synced_as": [str(marker.get("version"))], "shared": True}
    else:
        try:
            commit = git(repo_dir(), "rev-parse", "HEAD").strip()
            checkout = {"commit": commit, "synced_as": [r["version"] for r in versions if r["commit"] == commit]}
        except EnvError:
            pass
    modulepath = os.environ.get("MODULEPATH", "")
    node = {"platform": tag, "default_installed": bool(current and tag and covers_all(
        next((r for r in versions if r["version"] == current), {}), [tag])),
            "module_command": bool(os.environ.get("MODULESHOME") or os.environ.get("LMOD_CMD")),
            "modulepath_has_root": str(root_dir / "modulefiles") in modulepath.split(":")}
    checks = []
    if verify:
        row = next((r for r in versions if r["version"] == current), None)
        if row is None or tag is None:
            checks.append({"check": "default version installed for this desktop", "status": "fail"})
        else:
            prefix = root_dir / current / (tag if tag in row["platforms"] else f"conda-{tag.rsplit('-', 1)[-1]}")
            manifest = _read_json(prefix / "manifest.json") or {}
            try:
                spec = load_spec(env_dir_of(root_dir / current / "src") / "environments.json")
            except EnvError as err:
                spec = {"environments": {}}
                warnings.append(f"cannot read the environment spec of {current}: {err.message}")
            for item in manifest.get("environments") or []:
                env_spec = spec["environments"].get(item.get("name"), {})
                argv = [str(Path(item.get("prefix", "")) / "bin" / (env_spec.get("check") or ["python"])[0])]
                argv += list((env_spec.get("check") or ["python", "--version"])[1:])
                try:
                    result = run(argv, capture_output=True, text=True, timeout=300)
                    ok = result.returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    ok = False
                checks.append({"check": f"{item.get('name')}: {' '.join(env_spec.get('check') or ['python'])}",
                               "status": "pass" if ok else "fail"})
            if not checks:
                checks.append({"check": "environments in the manifest", "status": "fail"})
    if not node["modulepath_has_root"]:
        warnings.append(f"{root_dir}/modulefiles is not on MODULEPATH: run `module use {root_dir}/modulefiles` "
                        "(desktop images add edh-on-aws/env/z90-pai-modules.sh to /etc/profile.d)")
    data = {"root": str(root_dir), "exists": True, "default": current, "platforms": platforms, "versions": versions,
            "this_node": node, "checkout": checkout, "checks": checks}
    lines = [f"root:     {root_dir}", f"default:  {current or 'not set'}",
             f"platforms synced: {', '.join(platforms) or 'none'}", ""]
    lines.append(f"{'VERSION':<24} {'DEFAULT':<8} {'COMPLETE':<9} PLATFORMS")
    for row in versions:
        lines.append(f"{row['version']:<24} {'yes' if row['default'] else '':<8} "
                     f"{'yes' if row['complete'] else 'no':<9} {', '.join(row['platforms']) or '-'}")
    lines += ["", f"this desktop: {tag or 'unknown platform'}; default installed here: "
                  f"{'yes' if node['default_installed'] else 'no'}"]
    if checkout.get("commit"):
        lines.append(f"this checkout: {checkout['commit'][:12]} "
                     + (f"(synced as {', '.join(checkout['synced_as'])})" if checkout["synced_as"] else "(not synced)"))
    for item in checks:
        lines.append(f"  [{item['status'].upper()}] {item['check']}")
    _ok("env.status", json_mode, data, lines, warnings)
    if any(c["status"] == "fail" for c in checks):
        ctx.exit(9)


def register(group: click.Group) -> None:
    """Register `env` on the `pai edh` group."""
    group.add_command(env)
