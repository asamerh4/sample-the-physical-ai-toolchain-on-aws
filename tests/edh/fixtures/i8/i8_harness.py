"""Shared pytest fixtures for the identity tests (test_login.py, test_users.py).

- ``certificate``: a self-signed certificate like EDH's default one (module scope; needs the openssl command).
- ``edh``: the fake EDH from ``i8_fake_edh`` on 127.0.0.1 over HTTPS.
- ``env``: an isolated machine: its own state directory and home, no PAI or AWS variables, no AWS
  credentials and no OS keychain unless a test enables them (``enable_aws``, ``enable_keychain``);
  ``other_machine`` switches to another state directory (another computer). ``env.ssm`` holds EDH's SSM
  parameters that the AWS credentials can read once enabled.
- ``pai``: runs `pai edh ...` commands (identity, users, desktops, sharing) with the fake's settings
  (endpoint and certificate pin); ``interactive`` and ``passwords`` drive the terminal check and the password
  prompt.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from pai.edh import cmd_desktop, cmd_login, cmd_share, cmd_users, credentials
from pai.edh.config import EdhSettings

fake_edh = sys.modules["i8_fake_edh"]

PASSWORD = "Correct-Horse-7%battery"
OPS_PASSWORD = "Operator-Pass-42@desk"


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("the openssl command is needed to create the test certificate")
    return fake_edh.make_certificate(tmp_path_factory.mktemp("i8-cert"))


@pytest.fixture
def edh(certificate):
    cert, key, _ = certificate
    server = fake_edh.FakeEdh(cert, key).start()
    yield server
    server.stop()


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith(("PAI_EDH_", "AWS_")):
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PAI_EDH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    sm = fake_edh.FakeSecretsManager()
    ssm = fake_edh.FakeSsm()
    keychain = fake_edh.FakeKeychain()
    aws = {"session": fake_edh.FakeSession(sm, method=None, ssm=ssm)}
    monkeypatch.setattr(credentials, "_aws_session", lambda profile, region: aws["session"])
    monkeypatch.setattr(cmd_users, "_aws_session", lambda settings: aws["session"])
    monkeypatch.setattr(credentials, "_platform", lambda: "test-os")

    def enable_aws(method="sso"):
        aws["session"] = fake_edh.FakeSession(sm, method=method, ssm=ssm)

    def enable_keychain():
        real_which = shutil.which
        monkeypatch.setattr(credentials, "_platform", lambda: "darwin")
        monkeypatch.setattr(credentials.shutil, "which",
                            lambda name, *a, **k: "/usr/bin/security" if name == "security" else real_which(name, *a, **k))
        monkeypatch.setattr(credentials, "_run", keychain.run)

    def other_machine(name):
        monkeypatch.setenv("PAI_EDH_STATE_DIR", str(tmp_path / name))

    return SimpleNamespace(tmp=tmp_path, home=home, state=tmp_path / "state", sm=sm, ssm=ssm, keychain=keychain,
                           enable_aws=enable_aws, enable_keychain=enable_keychain, other_machine=other_machine)


def build_root() -> click.Group:
    @click.group()
    @click.pass_context
    def root(ctx):
        ctx.ensure_object(dict)

    cmd_login.register(root)
    cmd_users.register(root)
    cmd_desktop.register(root)
    cmd_share.register(root)
    return root


@pytest.fixture
def pai(edh, env, certificate, monkeypatch):
    root = build_root()
    state = {"interactive": False, "passwords": [], "prompts": []}
    monkeypatch.setattr(cmd_login, "_interactive", lambda: state["interactive"])

    def read_password(prompt):
        state["prompts"].append(prompt)
        return state["passwords"].pop(0) if state["passwords"] else ""

    monkeypatch.setattr(cmd_login, "_read_password", read_password)
    settings = EdhSettings(cluster_id="edh-test", endpoint=edh.url, user=None, tls_pin_sha256=certificate[2],
                           region="eu-west-1")

    def invoke(*args, input=None, interactive=False, passwords=(), settings_override=None, configured=True):
        """Run one command. ``configured=False`` injects no settings: the command resolves them itself, as on
        a computer with only the committed config.json, no PAI_EDH_* variables and what `login` remembered."""
        state["interactive"] = interactive
        state["passwords"] = list(passwords)
        state["prompts"] = []
        obj = {"settings": settings_override or settings} if configured else {}
        return CliRunner().invoke(root, [str(a) for a in args], input=input, obj=obj, catch_exceptions=False)

    invoke.settings = settings
    invoke.state = state
    return invoke


def login_alice(pai, edh, *extra):
    if "alice" not in edh.users:
        edh.add_user("alice", PASSWORD)
    result = pai("login", "--user", "alice", *extra, interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 0, result.output
    return result


def state_file(env) -> dict:
    return json.loads((env.state / "edh-test.json").read_text())


def everything_written(env) -> str:
    """Every file under the test machine's directories, every stored secret and keychain item, as one text."""
    parts = [p.read_text(encoding="utf-8", errors="replace") for p in env.tmp.rglob("*") if p.is_file()]
    parts += [item["value"] for item in env.sm.secrets.values()]
    parts += list(env.keychain.items.values())
    return "\n".join(parts)


def created_tokens(edh) -> list:
    """The token requests the CLI sent: password exchanges (``POST /api/user/tokens/authenticate``)."""
    return [json.loads(r.body) for r in edh.requests if r.method == "POST"
            and r.path in ("/api/user/tokens/authenticate", "/api/user/tokens")]
