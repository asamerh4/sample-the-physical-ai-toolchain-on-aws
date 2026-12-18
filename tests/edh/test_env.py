"""Tests for `pai edh env sync|status`: the pai CLI and PAI Python environments in a shared /apps tree.

Everything runs in temporary folders: a throwaway git checkout as the source and a temporary root instead of
/apps/pai. Python, venv and pip are stubbed by a fake runner; git, the generated Tcl modulefile (under tclsh)
and the activate script (under sh) run for real.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from pai.edh import cmd_env
from pai.edh.config import EdhSettings

REPO = Path(__file__).resolve().parents[2]
ENV_DIR = REPO / "edh-on-aws" / "env"
PIN = "ab" * 32
TOKEN = "edh_" + "S" * 47


def cli_runner():
    """A CliRunner whose result.stdout is stdout only (Click 8.1 needs mix_stderr=False; 8.2+ separates them)."""
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def make_cli():
    @click.group()
    @click.pass_context
    def edh(ctx):
        ctx.ensure_object(dict)

    cmd_env.register(edh)
    return edh


class FakeRun:
    """Plays python, venv, conda and pip. ``fail_on`` makes the first matching command fail."""

    def __init__(self, fail_on=None, check_rc=0):
        self.calls = []
        self.fail_on, self.check_rc = fail_on, check_rc

    def __call__(self, argv, **kwargs):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        joined = " ".join(argv)
        if self.fail_on and self.fail_on in joined:
            return subprocess.CompletedProcess(argv, 1, "", "ERROR: no matching distribution")
        if "ensurepip" in joined:
            return subprocess.CompletedProcess(argv, 0, "3.11.9\n", "")
        if argv[1:3] == ["-m", "venv"] or argv[1:2] == ["create"]:
            env_dir = Path(argv[3] if argv[1] == "-m" else argv[argv.index("--prefix") + 1])
            (env_dir / "bin").mkdir(parents=True)
            for exe in ("python", "pai", "vla"):
                (env_dir / "bin" / exe).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (env_dir / "bin" / exe).chmod(0o755)
        if "freeze" in argv:
            return subprocess.CompletedProcess(argv, 0, "click==8.1.7\nnumpy==2.2.6\n", "")
        if "version_info" in joined:
            return subprocess.CompletedProcess(argv, 0, "3.11.9\n", "")
        if argv[0].endswith(("/pai", "/vla")):
            return subprocess.CompletedProcess(argv, self.check_rc, "pai 0.1.0\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def matching(self, word):
        return [c for c in self.calls if any(word in a for a in c)]


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=ci@example.com", "-c", "user.name=ci", *args],
                   check=True, capture_output=True)


@pytest.fixture
def checkout(tmp_path):
    """A small git checkout that looks like the PAI repository to `sync`."""
    repo = tmp_path / "checkout"
    (repo / "pai").mkdir(parents=True)
    (repo / "pai" / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    (repo / "config.json").write_text(json.dumps({"aws": {"region": "us-east-2"}}) + "\n", encoding="utf-8")
    shutil.copytree(ENV_DIR, repo / "edh-on-aws" / "env")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "first")
    return repo


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "apps-pai"
    path.mkdir()
    path.chmod(0o2775)
    return path


def _settings(**extra):
    values = dict(cluster_id="edh-example", endpoint="https://edh.example.com", user="jdoe",
                  tls_pin_sha256=PIN, region="eu-west-1")
    values.update(extra)
    return EdhSettings(**values)


def sync(root, checkout, *args, run=None, settings=None, imds="eu-west-1", input_text=None):
    obj = {"runner": run or FakeRun(), "which": lambda name, *a, **k: f"/usr/bin/{name}",
           "settings": settings if settings is not None else _settings(), "imds_region": imds}
    argv = ["env", "sync", "--root", str(root), "--source", str(checkout), "--platform", "ubuntu22.04-x86_64",
            "--json", *args]
    return cli_runner().invoke(make_cli(), argv, obj=obj, input=input_text)


def status(root, *args, run=None, platform_tag="ubuntu22.04-x86_64"):
    obj = {"runner": run or FakeRun()}
    return cli_runner().invoke(make_cli(), ["env", "status", "--root", str(root), "--platform", platform_tag,
                                           "--json", *args], obj=obj)


def out(result):
    assert result.stdout, (result.output, result.exception)
    return json.loads(result.stdout)


def _version(checkout):
    commit = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True, text=True,
                            check=True).stdout.strip()
    return f"0.1.0-{commit[:7]}", commit


# ----------------------------------------------------------------------------------------------- spec

def test_the_committed_environment_spec_is_valid():
    spec = cmd_env.load_spec(ENV_DIR / "environments.json")
    assert spec["environments"]["pai"]["default"] is True
    assert spec["environments"]["pai"]["install"] == ["-e", "{src}"]
    assert spec["environments"]["pai-arena"]["default"] is False


@pytest.mark.parametrize("change", [
    lambda s: s["environments"]["pai"].update(module="Pai Module"),
    lambda s: s["environments"]["pai"].update(install=["-e", "{src}; rm -rf /"]),
    lambda s: s["environments"]["pai"].update(description="has $(subshell)"),
    lambda s: s["environments"]["pai"].update(default=False),
    lambda s: s.update(pip="pip; curl example.com"),
    lambda s: s.update(schema="other/1"),
])
def test_invalid_specs_are_refused(tmp_path, change):
    spec = json.loads((ENV_DIR / "environments.json").read_text(encoding="utf-8"))
    change(spec)
    path = tmp_path / "environments.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    with pytest.raises(cmd_env.EnvError):
        cmd_env.load_spec(path)


@pytest.mark.parametrize("release, machine, tag", [
    ({"ID": "ubuntu", "VERSION_ID": "22.04"}, "x86_64", "ubuntu22.04-x86_64"),
    ({"ID": "amzn", "VERSION_ID": "2023"}, "aarch64", "amzn2023-aarch64"),
    ({"ID": "rocky", "VERSION_ID": "9.4"}, "amd64", "rocky9.4-x86_64"),
])
def test_platform_tags(release, machine, tag):
    assert cmd_env.platform_tag(release, machine) == tag


def test_unknown_platforms_are_refused():
    with pytest.raises(cmd_env.EnvError):
        cmd_env.platform_tag({}, "x86_64")
    with pytest.raises(cmd_env.EnvError):
        cmd_env.platform_tag({"ID": "ubu ntu", "VERSION_ID": "1"}, "x86_64")


@pytest.mark.parametrize("kwargs", [dict(root="/apps/pai x"), dict(root="/apps/$HOME"), dict(version="1.0/../x"),
                                    dict(description="a {b}"), dict(module="Bad")])
def test_modulefile_values_are_validated(kwargs):
    values = dict(root="/apps/pai", version="0.1.0-abc1234", env_name="pai", module="pai", description="PAI CLI")
    values.update(kwargs)
    template = (ENV_DIR / "templates" / "modulefile.tcl").read_text(encoding="utf-8")
    with pytest.raises(cmd_env.EnvError):
        cmd_env.render_modulefile(template, **values)


# ----------------------------------------------------------------------------------------------- sync

def test_sync_installs_one_immutable_version_with_modules(root, checkout):
    version, commit = _version(checkout)
    run = FakeRun()
    result = sync(root, checkout, run=run)
    data = out(result)
    assert result.exit_code == 0, result.output
    assert data["data"]["status"] == "installed" and data["data"]["default"] == version
    prefix = root / version / "ubuntu22.04-x86_64"
    manifest = json.loads((prefix / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["commit"] == commit and manifest["environments"][0]["name"] == "pai"
    assert not (prefix / cmd_env.INCOMPLETE_MARKER).exists()
    assert (prefix / "envs" / "pai" / "pai-freeze.txt").read_text(encoding="utf-8").startswith("click==")
    marker = json.loads((root / version / "src" / cmd_env.SOURCE_MARKER).read_text(encoding="utf-8"))
    assert marker["commit"] == commit
    assert (root / version / "src" / "pai" / "__init__.py").is_file()
    assert os.readlink(root / "current") == version
    assert (root / "modulefiles" / "pai" / ".version").read_text(encoding="utf-8") == \
        f'#%Module1.0\nset ModulesVersion "{version}"\n'
    modulefile = (root / "modulefiles" / "pai" / version).read_text(encoding="utf-8")
    assert modulefile.startswith("#%Module1.0") and "@PAI_" not in modulefile
    assert "@PAI_" not in (root / version / "activate").read_text(encoding="utf-8")
    install = [c for c in run.calls if "install" in c and "-e" in c][0]
    assert install[-2:] == ["-e", str(root / version / "src")]
    # the same commit and platform again: nothing is rebuilt
    run2 = FakeRun()
    again = out(sync(root, checkout, run=run2))
    assert again["data"]["status"] == "present" and [c for c in run2.calls if c[1:3] == ["-m", "venv"]] == []


def test_the_shared_config_gets_only_non_secret_cluster_settings(root, checkout, monkeypatch):
    monkeypatch.setenv("PAI_EDH_TOKEN", TOKEN)
    version, _ = _version(checkout)
    assert sync(root, checkout, settings=_settings(aws_profile="admin-profile",
                                                   token_secret_id="physical-ai/edh/x/y")).exit_code == 0
    config = json.loads((root / version / "src" / "config.json").read_text(encoding="utf-8"))
    assert config["edh"] == {"clusterId": "edh-example", "endpoint": "https://edh.example.com",
                             "tlsPinSha256": PIN, "region": "eu-west-1"}
    assert config["aws"]["region"] == "eu-west-1"
    for path in root.rglob("*"):
        if path.is_file():
            text = path.read_bytes()
            assert TOKEN.encode() not in text and b"admin-profile" not in text and b"jdoe" not in text, path


def test_a_ca_bundle_is_copied_and_a_private_key_is_refused(root, checkout, tmp_path):
    bundle = tmp_path / "ca.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n", encoding="utf-8")
    version, _ = _version(checkout)
    assert sync(root, checkout, settings=_settings(tls_pin_sha256=None, ca_bundle=str(bundle))).exit_code == 0
    config = json.loads((root / version / "src" / "config.json").read_text(encoding="utf-8"))
    assert config["edh"]["caBundle"] == str(root / version / "src" / "edh-ca-bundle.pem")
    assert Path(config["edh"]["caBundle"]).read_text(encoding="utf-8") == bundle.read_text(encoding="utf-8")
    bundle.write_text(bundle.read_text() + "-----BEGIN PRIVATE KEY-----\nx\n", encoding="utf-8")
    other = tmp_path / "root2"
    other.mkdir()
    assert sync(other, checkout, settings=_settings(ca_bundle=str(bundle))).exit_code == 2


@pytest.mark.parametrize("prepare, code, words", [
    (lambda root, repo: (repo / "config.json").write_text("{}", encoding="utf-8"), 2, "uncommitted"),
    (lambda root, repo: shutil.rmtree(root), 2, "install -d -m 2775"),
    (lambda root, repo: root.chmod(0o555), 2, "cannot write"),
])
def test_sync_refuses_unsafe_starting_points(root, checkout, prepare, code, words):
    prepare(root, checkout)
    try:
        result = sync(root, checkout)
        assert result.exit_code == code
        error = out(result)["error"]
        assert words in error["message"] + error.get("hint", "")
    finally:
        if root.exists():
            root.chmod(0o775)


def test_sync_refuses_to_run_as_root(root, checkout, monkeypatch):
    monkeypatch.setattr(cmd_env.os, "geteuid", lambda: 0)
    result = sync(root, checkout)
    assert result.exit_code == 2 and "not as root" in out(result)["error"]["message"]
    assert list(root.iterdir()) == []


def test_a_second_sync_waits_for_the_lock(root, checkout):
    holder = subprocess.Popen(
        [sys.executable, "-c", "import fcntl, os, sys, time\n"
                               f"fd = os.open({str(root / cmd_env.LOCK_FILE)!r}, os.O_RDWR | os.O_CREAT)\n"
                               "fcntl.lockf(fd, fcntl.LOCK_EX)\nprint('locked', flush=True)\ntime.sleep(30)\n"],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        result = sync(root, checkout)
        assert result.exit_code == 8 and out(result)["error"]["code"] == "conflict"
    finally:
        holder.kill()
        holder.wait()


def test_the_default_moves_only_when_every_known_platform_has_the_version(root, checkout):
    first, _ = _version(checkout)
    assert sync(root, checkout).exit_code == 0
    other = cli_runner().invoke(make_cli(), ["env", "sync", "--root", str(root), "--source", str(checkout),
                                            "--platform", "amzn2023-x86_64", "--json"],
                               obj={"runner": FakeRun(), "which": lambda n, *a, **k: f"/usr/bin/{n}",
                                    "settings": _settings(), "imds_region": None})
    assert other.exit_code == 0, other.output
    (checkout / "config.json").write_text(json.dumps({"aws": {"region": "us-east-2"}, "x": 1}), encoding="utf-8")
    _git(checkout, "commit", "-qam", "second")
    second, _ = _version(checkout)
    result = out(sync(root, checkout))
    assert result["data"]["default"] == first
    assert any("amzn2023-x86_64" in w for w in result["warnings"])
    assert os.readlink(root / "current") == first
    other = cli_runner().invoke(make_cli(), ["env", "sync", "--root", str(root), "--source", str(checkout),
                                            "--platform", "amzn2023-x86_64", "--json"],
                               obj={"runner": FakeRun(), "which": lambda n, *a, **k: f"/usr/bin/{n}",
                                    "settings": _settings(), "imds_region": None})
    assert json.loads(other.stdout)["data"]["default"] == second
    assert os.readlink(root / "current") == second


def test_prune_keeps_n_and_n_minus_1_and_asks_first(root, checkout):
    versions = []
    for i in range(3):
        if i:
            (checkout / "config.json").write_text(json.dumps({"aws": {"region": "us-east-2"}, "i": i}),
                                                  encoding="utf-8")
            _git(checkout, "commit", "-qam", f"change {i}")
        assert sync(root, checkout).exit_code == 0
        versions.append(_version(checkout)[0])
        time.sleep(1.1)  # created_at has one-second resolution
    refused = sync(root, checkout, "--prune")
    assert refused.exit_code == 2 and versions[0] in out(refused)["error"]["hint"]
    assert (root / versions[0]).is_dir()
    result = out(sync(root, checkout, "--prune", "--yes"))
    assert result["data"]["removed"] == [versions[0]]
    assert not (root / versions[0]).exists() and not (root / "modulefiles" / "pai" / versions[0]).exists()
    assert (root / versions[1]).is_dir() and (root / versions[2]).is_dir()


def test_an_interrupted_install_is_rebuilt_but_unknown_content_is_kept(root, checkout):
    version, _ = _version(checkout)
    failing = FakeRun(fail_on="pip --disable-pip-version-check --no-input install -e")
    result = sync(root, checkout, run=failing)
    assert result.exit_code == 5 and "no matching distribution" in out(result)["error"]["message"]
    prefix = root / version / "ubuntu22.04-x86_64"
    assert (prefix / cmd_env.INCOMPLETE_MARKER).exists() and not (prefix / "manifest.json").exists()
    assert not (root / "current").exists()
    assert sync(root, checkout).exit_code == 0
    assert (prefix / "manifest.json").is_file()
    stray = root / version / "rocky9.4-x86_64"
    stray.mkdir()
    (stray / "notes.txt").write_text("someone else's\n", encoding="utf-8")
    result = cli_runner().invoke(make_cli(), ["env", "sync", "--root", str(root), "--source", str(checkout),
                                             "--platform", "rocky9.4-x86_64", "--json"],
                                obj={"runner": FakeRun(), "which": lambda n, *a, **k: f"/usr/bin/{n}",
                                     "settings": _settings(), "imds_region": None})
    assert result.exit_code == 8 and (stray / "notes.txt").is_file()


def test_a_version_name_cannot_be_reused_for_another_commit(root, checkout):
    assert sync(root, checkout, "--version", "2026.12.1").exit_code == 0
    (checkout / "config.json").write_text("{\"aws\": {}}", encoding="utf-8")
    _git(checkout, "commit", "-qam", "other")
    result = sync(root, checkout, "--version", "2026.12.1")
    assert result.exit_code == 8 and "synced from commit" in out(result)["error"]["message"]


def test_reserved_names_cannot_be_versions(root, checkout):
    for name in ("containers", "modulefiles", "current"):
        result = sync(root, checkout, "--version", name)
        assert result.exit_code == 2 and "reserved" in out(result)["error"]["message"]


def test_a_synced_copy_is_not_a_source(root, checkout):
    assert sync(root, checkout).exit_code == 0
    version, _ = _version(checkout)
    result = sync(root, root / version / "src")
    assert result.exit_code == 2 and "--source" in out(result)["error"]["hint"]


def test_conda_builds_serve_every_platform_of_the_machine_type(root, checkout):
    run = FakeRun()
    obj = {"runner": run, "which": lambda n, *a, **k: f"/opt/conda/bin/{n}", "settings": _settings(),
           "imds_region": None}
    result = cli_runner().invoke(make_cli(), ["env", "sync", "--root", str(root), "--source", str(checkout),
                                             "--conda", "mamba", "--platform", "conda-x86_64", "--json"], obj=obj)
    assert result.exit_code == 0, result.output
    create = run.matching("create")[0]
    assert create[:2] == ["/opt/conda/bin/mamba", "create"]
    assert ["--override-channels", "-c", "conda-forge"] == create[create.index("--override-channels"):][:3]
    assert "python=3.11" in create
    version, _ = _version(checkout)
    assert cmd_env.covers_all({"platforms": ["conda-x86_64"]}, ["ubuntu22.04-x86_64", "amzn2023-x86_64"])
    assert (root / version / "conda-x86_64" / "manifest.json").is_file()


def test_dry_run_changes_nothing(root, checkout):
    run = FakeRun()
    result = sync(root, checkout, "--dry-run", run=run)
    data = out(result)["data"]
    assert result.exit_code == 0 and data["dry_run"] is True and data["edh_settings"]["tlsPinSha256"] == "set"
    assert list(root.iterdir()) == [] and [c for c in run.calls if c[1:3] == ["-m", "venv"]] == []


def test_an_extra_environment_gets_its_own_module(root, checkout):
    result = sync(root, checkout, "--env", "pai-arena")
    assert result.exit_code == 0, result.output
    version, _ = _version(checkout)
    assert (root / "modulefiles" / "pai" / version).is_file()
    assert (root / "modulefiles" / "pai-arena" / version).is_file()
    assert (root / version / "ubuntu22.04-x86_64" / "envs" / "pai-arena" / "bin" / "vla").is_file()


# ----------------------------------------------------------------------------------------------- status

def test_status_reports_versions_and_verifies_this_node(root, checkout):
    assert sync(root, checkout).exit_code == 0
    version, commit = _version(checkout)
    result = status(root, "--verify")
    data = out(result)["data"]
    assert result.exit_code == 0, result.output
    assert data["default"] == version and data["platforms"] == ["ubuntu22.04-x86_64"]
    assert data["versions"][0]["complete"] is True and data["versions"][0]["modules"] == ["pai"]
    assert data["this_node"]["default_installed"] is True
    assert data["checks"] == [{"check": "pai: pai --version", "status": "pass"}]
    failing = status(root, "--verify", run=FakeRun(check_rc=1))
    assert failing.exit_code == 9
    elsewhere = out(status(root, platform_tag="rocky9.4-x86_64"))["data"]
    assert elsewhere["this_node"]["default_installed"] is False


def test_status_without_a_root_explains_the_setup(tmp_path):
    result = status(tmp_path / "missing")
    assert result.exit_code == 0 and out(result)["data"]["exists"] is False


# ----------------------------------------------------------------------------------------------- generated files

def _fake_install(root: Path, version: str, platform_tag: str) -> Path:
    prefix = root / version / platform_tag
    (prefix / "envs" / "pai" / "bin").mkdir(parents=True)
    (prefix / "envs" / "pai" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (prefix / "envs" / "pai" / "bin" / "python").chmod(0o755)
    (prefix / "manifest.json").write_text("{}", encoding="utf-8")
    return prefix


TCL_STUBS = r"""
set ::mode [lindex $argv 0]
set ::tcl_platform(machine) [lindex $argv 3]
proc module-whatis {args} {}
proc conflict {args} {}
proc module-info {what args} { if {$what eq "mode"} { return [expr {$::mode eq [lindex $args 0]}] } }
proc setenv {k v} { puts "setenv $k=$v" }
proc prepend-path {k v} { puts "prepend $k=$v" }
set fh [open [lindex $argv 1]]
set src [string map [list {/etc/os-release} [lindex $argv 2]] [read $fh]]
close $fh
if {[catch {eval $src} err]} { puts "ERROR: $err"; exit 1 }
"""


@pytest.fixture
def modulefile(tmp_path):
    if shutil.which("tclsh") is None:
        pytest.skip("tclsh is not installed")
    root = tmp_path / "root"
    template = (ENV_DIR / "templates" / "modulefile.tcl").read_text(encoding="utf-8")
    path = tmp_path / "pai-module"
    path.write_text(cmd_env.render_modulefile(template, root=str(root), version="0.1.0-abc1234", env_name="pai",
                                              module="pai", description="Physical AI Toolchain CLI"),
                    encoding="utf-8")
    stubs = tmp_path / "stubs.tcl"
    stubs.write_text(TCL_STUBS, encoding="utf-8")
    release = tmp_path / "os-release"
    release.write_text('NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="22.04"\n', encoding="utf-8")

    def load(mode="load", machine="x86_64"):
        return subprocess.run(["tclsh", str(stubs), mode, str(path), str(release), machine],
                              capture_output=True, text=True)

    return {"root": root, "load": load}


def test_modulefile_selects_this_platforms_environment(modulefile):
    prefix = _fake_install(modulefile["root"], "0.1.0-abc1234", "ubuntu22.04-x86_64")
    result = modulefile["load"]()
    assert result.returncode == 0, result.stdout
    assert f"prepend PATH={prefix}/envs/pai/bin" in result.stdout
    assert f"setenv VIRTUAL_ENV={prefix}/envs/pai" in result.stdout
    assert "PAI_SHARED_CONTAINERS_DIR" not in result.stdout  # no shared container store any more


def test_modulefile_falls_back_to_a_conda_build_and_errors_otherwise(modulefile):
    missing = modulefile["load"]()
    assert missing.returncode == 1 and "not installed for ubuntu22.04-x86_64" in missing.stdout
    assert modulefile["load"]("unload").returncode == 0
    prefix = _fake_install(modulefile["root"], "0.1.0-abc1234", "conda-x86_64")
    result = modulefile["load"]()
    assert result.returncode == 0 and f"prepend PATH={prefix}/envs/pai/bin" in result.stdout
    assert modulefile["load"](machine="aarch64").returncode == 1


def test_activate_script_works_without_environment_modules(tmp_path):
    root = tmp_path / "root"
    machine = subprocess.run(["uname", "-m"], capture_output=True, text=True).stdout.strip()
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    prefix = _fake_install(root, "0.1.0-abc1234", f"ubuntu22.04-{machine}")
    template = (ENV_DIR / "templates" / "activate.sh").read_text(encoding="utf-8")
    activate = root / "0.1.0-abc1234" / "activate"
    activate.write_text(cmd_env.render_activate(template, root=str(root), version="0.1.0-abc1234"), encoding="utf-8")
    release = tmp_path / "os-release"
    release.write_text('ID=ubuntu\nVERSION_ID="22.04"\n', encoding="utf-8")
    script = f'. "{activate}"; printf "%s\\n%s\\n" "$VIRTUAL_ENV" "$PATH"'
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin", "PAI_OS_RELEASE": str(release)})
    venv, path = result.stdout.splitlines()
    assert venv == str(prefix / "envs" / "pai") and path.startswith(f"{prefix}/envs/pai/bin:")
    release.write_text('ID=rocky\nVERSION_ID="9"\n', encoding="utf-8")
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin", "PAI_OS_RELEASE": str(release)})
    assert "not installed for rocky9" in result.stderr and result.stdout.splitlines()[0] == ""


def test_env_scripts_are_valid_shell():
    sync_script = ENV_DIR / "pai-env-sync.sh"
    assert sync_script.stat().st_mode & 0o100
    assert subprocess.run(["bash", "-n", str(sync_script)]).returncode == 0
    assert subprocess.run(["sh", "-n", str(ENV_DIR / "z90-pai-modules.sh")]).returncode == 0
    assert subprocess.run(["sh", "-n", str(ENV_DIR / "templates" / "activate.sh")]).returncode == 0
    if shutil.which("shellcheck"):
        result = subprocess.run(["shellcheck", "-S", "warning", str(sync_script), str(ENV_DIR / "z90-pai-modules.sh"),
                                 str(ENV_DIR / "templates" / "activate.sh")], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout


def test_profile_snippet_adds_the_modules_once(tmp_path):
    (tmp_path / "modulefiles").mkdir()
    snippet = ENV_DIR / "z90-pai-modules.sh"
    script = f'. "{snippet}"; . "{snippet}"; printf "%s" "$MODULEPATH"'
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin", "PAI_ENV_ROOT": str(tmp_path), "MODULEPATH": "/usr/share/m"})
    assert result.stdout == f"/usr/share/m:{tmp_path}/modulefiles"
