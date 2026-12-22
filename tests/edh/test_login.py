"""Tests for `pai edh login`, `whoami`, `logout` and `token` against a fake EDH 26.11.0 over HTTPS.

What they pin down: the password login (GET /ping, then one POST /api/user/tokens/authenticate with the user and
password headers and no session), the scope document sent exactly, the password never reaching output, logs or
storage,
the layered token store (Secrets Manager, keychain, owner-only file), the operator role refused for
non-administrators, the TLS pin checked before anything is sent, a portal URL that EDH does not record refused
before anything is sent, reuse and replacement of tokens (also from a second computer, which then needs no
settings), the five-token limit, pasted tokens for SSO clusters, renewal, logout with confirmation, and sharing
changes made on a one-time portal session because EDH refuses them for tokens.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import re
import stat
import sys
from datetime import timedelta
from pathlib import Path

import click
import pytest

from pai.edh import cmd_login, cmd_share, credentials
from pai.edh.client import HEADER_TOKEN, HEADER_USER
from pai.edh.config import EdhSettings

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "i8"
SCOPES = Path(cmd_login.__file__).resolve().parent / "scopes"


def _load(name):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


fake_edh = _load("i8_fake_edh")
harness = _load("i8_harness")
certificate, edh, env, pai = harness.certificate, harness.edh, harness.env, harness.pai
PASSWORD, OPS_PASSWORD = harness.PASSWORD, harness.OPS_PASSWORD
login_alice, state_file = harness.login_alice, harness.state_file
everything_written, created_tokens = harness.everything_written, harness.created_tokens


# ---------------------------------------------------------------------------------------------------------
# password login
# ---------------------------------------------------------------------------------------------------------


def scope_role_of(token: dict) -> str:
    """`user`, `operator` or `custom`: the scope document a fake-EDH token was created with."""
    return cmd_login.scope_role(token.get("permissions"))

def test_password_login_exchanges_the_password_for_a_scoped_token_in_one_call(pai, edh, env):
    edh.add_user("alice", PASSWORD)
    result = pai("login", "--user", "alice", interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 0, result.output

    assert [(r.method, r.path) for r in edh.requests] == [("GET", "/ping"), ("POST", "/api/user/tokens/authenticate")]
    assert edh.requests[0].edh_headers() == [], "the reachability check runs before the password is asked for"
    create = edh.calls("POST", "/api/user/tokens/authenticate")[0]
    assert create.header("X-EDH-USER") == "alice" and create.header("X-EDH-PASSWORD") == PASSWORD
    assert create.header("X-EDH-TOKEN") is None and create.header("Cookie") is None, "no token and no session"
    assert create.header("Content-Type") == "application/json" and create.header("Accept") == "application/json"
    body = json.loads(create.body)
    assert body["permissions"] == json.loads((SCOPES / "user.json").read_text())
    assert body["lifetime_hours"] == 720 and body["renewable"] is True
    assert set(body) == {"name", "permissions", "lifetime_hours", "renewable"}
    assert PASSWORD not in create.body.decode(), "the password travels in its header only"
    assert re.fullmatch(r"pai-cli-[a-z0-9-]{1,40}-[0-9a-f]{6}", body["name"])
    assert edh.calls("POST", "/auth") == [] and edh.issued_sessions == [] and edh.sessions == {}

    [token] = edh.active_tokens("alice")
    assert token["permissions"] == body["permissions"]
    assert token["hint"] in result.stdout and token["token"] not in result.output
    stored = state_file(env)
    assert stored["token"] == token["token"] and stored["user"] == "alice" and stored["token_store"] == "file"
    assert stat.S_IMODE((env.state / "edh-test.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(env.state.stat().st_mode) == 0o700

    whoami = pai("whoami", "--json")
    assert whoami.exit_code == 0, whoami.output
    doc = json.loads(whoami.stdout)
    assert doc["ok"] and doc["data"]["user"] == "alice" and doc["data"]["api_token"]["hint"] == token["hint"]
    assert doc["data"]["api_token"]["scope"] == "user"
    assert token["token"] not in whoami.output


def test_password_and_session_cookie_never_reach_output_logs_or_storage(pai, edh, env, caplog):
    caplog.set_level(logging.DEBUG)
    env.enable_aws()
    env.enable_keychain()
    edh.add_user("alice", PASSWORD)
    first = pai("login", "--user", "alice", interactive=True, passwords=["wrong-password-1", PASSWORD])
    assert first.exit_code == 0, first.output
    second = pai("login", "--user", "alice", "--force", "--store", "file", interactive=True, passwords=[PASSWORD])
    assert second.exit_code == 0, second.output

    outputs = first.output + second.output + caplog.text
    written = everything_written(env)
    for secret in [PASSWORD, "wrong-password-1", *edh.issued_sessions]:
        assert secret not in outputs
        assert secret not in written
    for token in edh.tokens.values():
        assert token["token"] not in outputs
    assert edh.sessions == {}
    assert all("EDH password for alice" in p for p in pai.state["prompts"])


def test_tls_pin_mismatch_stops_before_anything_is_sent(pai, edh, env, certificate):
    edh.add_user("alice", PASSWORD)
    wrong = EdhSettings(cluster_id="edh-test", endpoint=edh.url, user=None, tls_pin_sha256="0" * 64)
    result = pai("login", "--user", "alice", interactive=True, passwords=[PASSWORD], settings_override=wrong)
    assert result.exit_code == 7, result.output
    assert edh.requests == [], "no request may reach a server whose certificate does not match the pin"
    assert pai.state["prompts"] == [], "the password is not even asked for"
    assert "edh.tlsPinSha256" in result.output and "tls-pin --from-acm" in result.output
    assert PASSWORD not in result.output
    # No trust on first use: the fingerprint of the certificate the server presented is never offered.
    assert certificate[2] not in result.output.lower()
    assert re.search(r"[0-9a-f]{64}", result.output.lower()) is None
    as_json = pai("login", "--user", "alice", "--json", interactive=True, passwords=[PASSWORD],
                  settings_override=wrong)
    assert as_json.exit_code == 7 and certificate[2] not in as_json.output.lower()


def test_a_portal_url_that_edh_does_not_record_is_refused_before_anything_is_sent(pai, edh, env):
    env.enable_aws()  # the caller's AWS credentials can read EDH's SSM parameters
    edh.add_user("alice", PASSWORD)
    env.ssm.parameters["/edh/edh-test/configuration/LoadBalancerDNSName"] = "portal.edh.example.com"
    env.ssm.parameters["/edh/edh-test/configuration/ControllerWebUIUrl"] = "https://controller.edh.example.com:8443"
    result = pai("login", "--user", "alice", interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 2, result.output
    assert "differs from the EDH cluster's own entry" in result.output and "portal.edh.example.com" in result.output
    assert edh.requests == [] and pai.state["prompts"] == [], "no password prompt and nothing sent"
    _, token = edh.issue_token("alice", cmd_login.load_scope("user"), name="portal")
    pasted = pai("login", "--user", "alice", "--token-stdin", input=token + "\n")
    assert pasted.exit_code == 2 and edh.requests == [] and token not in pasted.output
    assert env.sm.secrets == {}


@pytest.mark.parametrize("key, value", [("LoadBalancerDNSName", "127.0.0.1"),
                                        ("ControllerWebUIUrl", "https://127.0.0.1:8443"),
                                        ("LoadBalancerDNSName", "127.0.0.1.")])
def test_a_portal_url_that_edh_records_is_accepted(pai, edh, env, key, value):
    env.enable_aws()
    env.ssm.parameters[f"/edh/edh-test/configuration/{key}"] = value
    env.ssm.parameters["/edh/edh-test/configuration/" + ("ControllerWebUIUrl" if key == "LoadBalancerDNSName"
                                                         else "LoadBalancerDNSName")] = "other.edh.example.com"
    result = login_alice(pai, edh)
    assert "Logged in to edh-test as alice" in result.stdout
    assert env.ssm.calls and all(name.startswith("/edh/edh-test/configuration/")
                                 for _, names in env.ssm.calls for name in names)


@pytest.mark.parametrize("ssm_access", ["no AWS credentials", "AccessDeniedException", "no parameters"])
def test_the_portal_check_is_skipped_without_a_readable_edh_record(pai, edh, env, ssm_access):
    if ssm_access != "no AWS credentials":
        env.enable_aws()
        env.ssm.fail = ssm_access if ssm_access.endswith("Exception") else None
    result = login_alice(pai, edh, "--json")
    assert json.loads(result.stdout)["warnings"] == [] or ssm_access == "no AWS credentials"
    assert "differs" not in result.output


def test_three_wrong_passwords_end_with_exit_3_and_no_token(pai, edh):
    edh.add_user("alice", PASSWORD)
    result = pai("login", "--user", "alice", interactive=True, passwords=["a1", "b2", "c3"])
    assert result.exit_code == 3, result.output
    assert len(pai.state["prompts"]) == 3 and len(edh.calls("POST", "/api/user/tokens/authenticate")) == 3
    assert edh.tokens == {} and edh.calls("POST", "/auth") == []


@pytest.mark.parametrize("reply, code, text", [
    (lambda: fake_edh.Reply(404, "<!doctype html><title>404 Not Found</title>"), 5, "password exchange"),
    (lambda: fake_edh._json(400, "Feature not available on this EDH cluster. Please contact your Administrator to "
                                 "enable it.", success=False), 3, "API tokens are not available"),
    (lambda: fake_edh._json(403, "Path '/api/dcv/virtual_desktops/create' is blocked by admin policy",
                            success=False), 3, "token policy refused the scope"),
])
def test_a_refused_password_exchange_stops_with_a_clear_exit_and_no_token(pai, edh, monkeypatch, reply, code, text):
    edh.add_user("alice", PASSWORD)
    monkeypatch.setattr(edh, "_authenticate", lambda r: reply())
    result = pai("login", "--user", "alice", interactive=True, passwords=[PASSWORD, PASSWORD])
    assert result.exit_code == code and text in result.output, result.output
    assert len(pai.state["prompts"]) == 1, "only a wrong password is asked again"
    assert edh.tokens == {} and PASSWORD not in result.output


def test_password_prompt_needs_a_terminal(pai, edh):
    edh.add_user("alice", PASSWORD)
    result = pai("login", "--user", "alice", interactive=False)
    assert result.exit_code == 2 and "terminal" in result.output
    assert edh.requests == [] and pai.state["prompts"] == []


def test_invalid_user_name_is_refused_before_any_call(pai, edh):
    result = pai("login", "--user", "-bad name", interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 2 and edh.requests == []


# ---------------------------------------------------------------------------------------------------------
# operator role
# ---------------------------------------------------------------------------------------------------------

def test_operator_login_uses_the_operator_scope_and_stays_on_this_machine(pai, edh, env):
    env.enable_aws()  # even with AWS credentials the operator token is not put into Secrets Manager
    edh.add_user("ops", OPS_PASSWORD, sudo=True)
    result = pai("login", "--user", "ops", "--role", "operator", interactive=True, passwords=[OPS_PASSWORD])
    assert result.exit_code == 0, result.output
    [body] = created_tokens(edh)
    assert body["permissions"] == json.loads((SCOPES / "operator.json").read_text())
    assert body["lifetime_hours"] == 8 and body["renewable"] is False
    assert body["name"].startswith("pai-cli-admin-")
    assert env.sm.secrets == {}
    # Its own state file next to the regular login's (never Secrets Manager), so it replaces no regular token.
    assert json.loads((env.state / "edh-test.operator.json").read_text())["token_store"] == "file"
    assert not (env.state / "edh-test.json").exists()
    assert "not renewable" in result.stdout
    assert pai("login", "--user", "ops", "--role", "operator", "--store", "secretsmanager",
               interactive=True, passwords=[OPS_PASSWORD]).exit_code == 2


def test_operator_role_is_refused_for_a_user_who_is_not_an_administrator(pai, edh, env):
    edh.add_user("bob", PASSWORD, sudo=False)
    result = pai("login", "--user", "bob", "--role", "operator", interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 3, result.output
    assert "not an EDH administrator" in result.output and "revoked again" in result.output
    # EDH creates the token before anyone can ask about the administrator flag: the new token asks, then is revoked.
    [check] = edh.calls("GET", "/api/ldap/sudo")
    assert check.query == {"user": ["bob"]} and check.header("X-EDH-USER") == "bob"
    assert len(edh.tokens) == 1 and edh.active_tokens("bob") == []
    assert not (env.state / "edh-test.json").exists(), "nothing is stored for a refused operator login"


# ---------------------------------------------------------------------------------------------------------
# token store layers
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("aws, keychain, choice, expected", [
    ("sso", False, "auto", "secretsmanager"),
    (None, True, "auto", "keychain"),
    (None, False, "auto", "file"),
    ("iam-role", False, "auto", "file"),       # a shared machine role is not used for personal tokens
    ("sso", True, "file", "file"),
    ("sso", True, "keychain", "keychain"),
])
def test_store_fallbacks(pai, edh, env, aws, keychain, choice, expected):
    if aws:
        env.enable_aws(aws)
    if keychain:
        env.enable_keychain()
    result = login_alice(pai, edh, "--store", choice, "--json")
    doc = json.loads(result.stdout)
    assert doc["data"]["store"] == expected
    [token] = edh.active_tokens("alice")
    state = state_file(env)
    assert state["user"] == "alice" and state["token_store"] == expected
    in_sm = "physical-ai/edh/edh-test/alice" in env.sm.secrets
    assert in_sm == (expected == "secretsmanager")
    if expected == "secretsmanager":
        assert json.loads(env.sm.secrets["physical-ai/edh/edh-test/alice"]["value"])["token"] == token["token"]
    assert bool(env.keychain.items) == (expected == "keychain")
    assert (state["token"] == token["token"]) == (expected == "file")
    if aws == "iam-role":
        assert any("machine role" in w for w in doc["warnings"])
    whoami = pai("whoami", "--json")
    assert whoami.exit_code == 0 and json.loads(whoami.stdout)["data"]["store"] == expected


def test_a_store_that_cannot_be_used_revokes_the_new_token_again(pai, edh, env):
    edh.add_user("alice", PASSWORD)
    result = pai("login", "--user", "alice", "--store", "secretsmanager", interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 5, result.output
    assert "revoked again" in result.output
    assert edh.active_tokens("alice") == [] and len(edh.tokens) == 1
    assert edh.sessions == {}


# ---------------------------------------------------------------------------------------------------------
# reuse, replacement and the token limit
# ---------------------------------------------------------------------------------------------------------

def test_valid_stored_token_is_reused_and_force_replaces_it(pai, edh, env):
    login_alice(pai, edh)
    [first] = edh.active_tokens("alice")
    again = pai("login", "--user", "alice", interactive=True, passwords=[PASSWORD])
    assert again.exit_code == 0 and "Already logged in" in again.stdout
    assert len(created_tokens(edh)) == 1 and pai.state["prompts"] == []

    forced = pai("login", "--user", "alice", "--force", interactive=True, passwords=[PASSWORD])
    assert forced.exit_code == 0, forced.output
    assert edh.tokens[first["id"]]["revoked"] is True
    [second] = edh.active_tokens("alice")
    assert state_file(env)["token"] == second["token"] and second["id"] != first["id"]


def test_a_second_computer_reuses_the_shared_token_and_then_needs_no_settings(pai, edh, env):
    env.enable_aws()
    login_alice(pai, edh)  # the first computer: the token goes to Secrets Manager, shared by her computers
    [token] = edh.active_tokens("alice")
    assert "physical-ai/edh/edh-test/alice" in env.sm.secrets

    env.other_machine("second-laptop")  # nothing configured there, nothing remembered yet
    pin = pai.settings.tls_pin_sha256
    login = pai("login", "--user", "alice", "--endpoint", edh.url, "--cluster-id", "edh-test", "--tls-pin", pin,
                interactive=True, passwords=[PASSWORD], configured=False)
    assert login.exit_code == 0, login.output
    assert "Already logged in to edh-test as alice" in login.stdout
    assert pai.state["prompts"] == [] and len(created_tokens(edh)) == 1, "no password and no new token"
    path = env.tmp / "second-laptop" / "edh-test.json"
    state = json.loads(path.read_text())
    assert (state["user"], state["token_store"], state["token"]) == ("alice", "secretsmanager", None)
    assert state["endpoint"] == edh.url and state["tls_cert_sha256"] == pin and state["token_id"] == token["id"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and token["token"] not in path.read_text()

    edh.add_desktop("alice", "isaac01")
    edh.add_desktop("bob", "notmine01")
    listing = pai("desktop", "list", "--json", configured=False)  # no flag, variable or config value
    assert listing.exit_code == 0, listing.output
    assert [d["name"] for d in json.loads(listing.stdout)["data"]["desktops"]] == ["isaac01"]
    whoami = pai("whoami", "--json", configured=False)
    assert whoami.exit_code == 0, whoami.output
    assert json.loads(whoami.stdout)["data"]["store"] == "secretsmanager"
    again = pai("login", interactive=True, passwords=[PASSWORD], configured=False)
    assert again.exit_code == 0 and "Already logged in" in again.stdout and pai.state["prompts"] == []


def test_every_command_finds_the_remembered_login_without_any_setting(pai, edh, env):
    login_alice(pai, edh, "--endpoint", edh.url, "--cluster-id", "edh-test")
    edh.add_desktop("alice", "isaac01")
    for command in (("desktop", "list", "--json"), ("whoami", "--json"), ("token", "list", "--json")):
        result = pai(*command, configured=False)
        assert result.exit_code == 0, (command, result.output)
    listed = len(edh.calls("GET", "/api/dcv/virtual_desktops/list"))
    (env.state / "edh-test.json").chmod(0o644)  # a state file others can change is never trusted
    refused = pai("desktop", "list", configured=False)
    assert refused.exit_code == 3 and "chmod 600" in refused.output, refused.output
    assert len(edh.calls("GET", "/api/dcv/virtual_desktops/list")) == listed, "nothing was sent"


def test_an_operator_login_keeps_the_regular_token_of_the_same_person(pai, edh, env):
    env.enable_aws()  # the regular token is in Secrets Manager, shared with the person's other computers
    edh.add_user("alice", PASSWORD, sudo=True)
    login_alice(pai, edh)
    regular_secret = dict(env.sm.secrets)
    assert regular_secret, "the regular token went to Secrets Manager"
    operator = pai("login", "--user", "alice", "--role", "operator", interactive=True, passwords=[PASSWORD])
    assert operator.exit_code == 0 and "Already logged in" not in operator.stdout
    tokens = edh.active_tokens("alice")
    scopes = sorted(scope_role_of(t) for t in tokens)
    assert scopes == ["operator", "user"], "the operator login revokes nothing of the other role"
    assert env.sm.secrets == regular_secret, "the shared regular token is neither blanked nor replaced"
    # Regular commands keep the regular token; the admin commands and `--role operator` use the operator token.
    assert pai("whoami", "--json").exit_code == 0
    who = json.loads(pai("whoami", "--json").stdout)["data"]
    assert who["role"] == "user" and who["api_token"]["scope"] == "user"
    admin = json.loads(pai("whoami", "--role", "operator", "--json").stdout)["data"]
    assert admin["api_token"]["scope"] == "operator" and admin["store"] in ("keychain", "file")
    # A second operator login replaces only the operator token.
    again = pai("login", "--user", "alice", "--role", "operator", "--force", interactive=True, passwords=[PASSWORD])
    assert again.exit_code == 0
    assert sorted(scope_role_of(t) for t in edh.active_tokens("alice")) == ["operator", "user"]
    assert env.sm.secrets == regular_secret
    out = pai("logout", "--role", "operator", "--yes")
    assert out.exit_code == 0 and [scope_role_of(t) for t in edh.active_tokens("alice")] == ["user"]
    assert env.sm.secrets == regular_secret, "logging out of the operator role leaves the regular token"


def test_logout_names_the_other_role_when_only_that_one_is_stored(pai, edh, env):
    edh.add_user("ops", OPS_PASSWORD, sudo=True)
    assert pai("login", "--user", "ops", "--role", "operator", interactive=True,
               passwords=[OPS_PASSWORD]).exit_code == 0
    result = pai("logout", "--yes")
    assert result.exit_code == 0 and "nothing to do" in result.stdout
    assert "pai edh logout --role operator" in result.stdout
    assert len(edh.active_tokens("ops")) == 1, "the operator token is left alone"


def test_token_limit_frees_the_slot_of_this_machines_old_token(pai, edh, env):
    login_alice(pai, edh)
    [mine] = edh.active_tokens("alice")
    for n in range(4):
        edh.issue_token("alice", {"allow": {"/api/user/tokens": ["GET"]}}, name=f"laptop-{n}")
    result = pai("login", "--user", "alice", "--force", interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 0, result.output
    assert edh.tokens[mine["id"]]["revoked"] is True
    assert len(edh.active_tokens("alice")) == 5


def test_token_limit_without_an_old_token_lists_the_existing_ones(pai, edh):
    edh.add_user("alice", PASSWORD)
    for n in range(5):
        edh.issue_token("alice", {"allow": {"/api/user/tokens": ["GET"]}}, name=f"laptop-{n}")
    result = pai("login", "--user", "alice", "--json", interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 3
    doc = json.loads(result.stdout)
    assert doc["ok"] is False and len(doc["data"]["existing_tokens"]) == 5
    assert "My API Tokens" in doc["error"]["hint"]
    assert edh.sessions == {}


# ---------------------------------------------------------------------------------------------------------
# pasted tokens (SSO and MFA clusters)
# ---------------------------------------------------------------------------------------------------------

def test_token_stdin_stores_a_portal_token_without_a_password(pai, edh, env):
    edh.add_user("alice", PASSWORD)
    token_id, token = edh.issue_token("alice", cmd_login.load_scope("user"), name="portal")
    result = pai("login", "--user", "alice", "--token-stdin", "--json", input=token + "\n")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["data"]["api_token"]["id"] == token_id and doc["warnings"] == []
    assert edh.calls("POST", "/auth") == [] and pai.state["prompts"] == []
    assert token not in result.output
    assert state_file(env)["token"] == token
    assert pai("whoami").exit_code == 0


def test_token_stdin_warns_about_a_broader_scope_and_revokes_the_previous_token(pai, edh, env):
    login_alice(pai, edh)
    [old] = edh.active_tokens("alice")
    _, broad = edh.issue_token("alice", {"allow": {"/api/*": ["*"]}}, name="portal-broad")
    result = pai("login", "--user", "alice", "--token-stdin", "--json", input=broad + "\n")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert any("does not use" in w for w in doc["warnings"])
    assert edh.tokens[old["id"]]["revoked"] is True


@pytest.mark.parametrize("pasted, code", [("not-a-token", 2), ("edh_" + "a" * 47, 2)])
def test_token_stdin_refuses_text_that_is_not_a_token(pai, edh, pasted, code):
    result = pai("login", "--user", "alice", "--token-stdin", input=pasted + "\n")
    assert result.exit_code == code and edh.requests == []


def test_token_stdin_refuses_another_users_token(pai, edh):
    edh.add_user("alice", PASSWORD)
    edh.add_user("bob", PASSWORD)
    _, bobs = edh.issue_token("bob", cmd_login.load_scope("user"))
    result = pai("login", "--user", "alice", "--token-stdin", input=bobs + "\n")
    assert result.exit_code == 3 and bobs not in result.output


# ---------------------------------------------------------------------------------------------------------
# whoami, token list, token renew, token scope
# ---------------------------------------------------------------------------------------------------------

def test_token_list_shows_hints_and_never_the_token_ip_or_permissions(pai, edh):
    login_alice(pai, edh)
    edh.issue_token("alice", {"allow": {"/api/user/tokens": ["GET"]}}, name="other-laptop")
    result = pai("token", "list", "--json")
    assert result.exit_code == 0, result.output
    items = json.loads(result.stdout)["data"]["api_tokens"]
    assert len(items) == 2 and sum(i["current"] for i in items) == 1
    for item in items:
        assert "permissions" not in item and "last_used_ip" not in item
    assert "192.0.2.10" not in result.output
    for token in edh.tokens.values():
        assert token["token"] not in result.output
    text = pai("token", "list")
    assert text.exit_code == 0 and "* = the token pai uses" in text.stdout


def test_token_renew_only_when_it_extends_the_token(pai, edh, env):
    login_alice(pai, edh)
    [token] = edh.active_tokens("alice")
    noop = pai("token", "renew", "--json")
    assert noop.exit_code == 0 and json.loads(noop.stdout)["data"]["renewed"] is False
    assert edh.calls("POST", f"/api/user/tokens/{token['id']}/renew") == []

    edh.tokens[token["id"]]["expires_at"] = fake_edh._now() + timedelta(hours=5)
    renewed = pai("token", "renew", "--json")
    assert renewed.exit_code == 0, renewed.output
    data = json.loads(renewed.stdout)["data"]
    assert data["renewed"] is True and data["renewal_hours"] == 24
    assert edh.tokens[token["id"]]["renewal_count"] == 1
    stored = credentials.parse_time(state_file(env)["expires_at"])
    assert abs((stored - edh.tokens[token["id"]]["expires_at"]).total_seconds()) < 2


def test_operator_tokens_are_not_renewable(pai, edh):
    edh.add_user("ops", OPS_PASSWORD, sudo=True)
    assert pai("login", "--user", "ops", "--role", "operator", interactive=True,
               passwords=[OPS_PASSWORD]).exit_code == 0
    result = pai("token", "renew", "--role", "operator")
    assert result.exit_code == 3 and "not renewable" in result.output


def test_whoami_without_a_token_exits_3(pai):
    result = pai("whoami")
    assert result.exit_code == 3 and "pai edh login" in result.output


def test_token_scope_prints_the_scope_documents_exactly(pai):
    for role in ("user", "operator"):
        result = pai("token", "scope", "--role", role)
        assert result.exit_code == 0
        assert json.loads(result.stdout) == json.loads((SCOPES / f"{role}.json").read_text())


def test_token_scope_with_json_is_one_envelope(pai):
    for role in ("user", "operator"):
        result = pai("token", "scope", "--role", role, "--json")
        assert result.exit_code == 0
        doc = json.loads(result.stdout)
        assert doc["schema"] == "pai.edh/v1" and doc["command"] == "token.scope" and doc["ok"] is True
        assert doc["data"] == {"role": role, "scope": json.loads((SCOPES / f"{role}.json").read_text())}


# ---------------------------------------------------------------------------------------------------------
# logout
# ---------------------------------------------------------------------------------------------------------

def test_logout_needs_confirmation_then_revokes_and_deletes(pai, edh, env):
    login_alice(pai, edh)
    [token] = edh.active_tokens("alice")
    refused = pai("logout")
    assert refused.exit_code == 2 and edh.active_tokens("alice")
    declined = pai("logout", input="n\n", interactive=True)
    assert declined.exit_code == 1 and edh.active_tokens("alice")
    assert (env.state / "edh-test.json").exists()

    done = pai("logout", input="y\n", interactive=True)
    assert done.exit_code == 0, done.output
    assert edh.tokens[token["id"]]["revoked"] is True
    assert not (env.state / "edh-test.json").exists()
    assert pai("whoami").exit_code == 3
    assert pai("logout").exit_code == 0  # nothing to do


def test_logout_keeps_the_token_when_edh_is_unreachable_unless_local_only(pai, edh, env):
    login_alice(pai, edh)
    edh.stop()
    unreachable = pai("logout", "--yes")
    assert unreachable.exit_code == 7, unreachable.output
    assert (env.state / "edh-test.json").exists()
    local = pai("logout", "--yes", "--local-only", "--json")
    assert local.exit_code == 0
    doc = json.loads(local.stdout)
    assert doc["data"]["revoked"] == [] and any("not revoked" in w for w in doc["warnings"])
    assert not (env.state / "edh-test.json").exists()


def test_logout_from_secrets_manager_leaves_no_usable_token(pai, edh, env):
    env.enable_aws()
    login_alice(pai, edh)
    assert pai("logout", "--yes").exit_code == 0
    secret = json.loads(env.sm.secrets["physical-ai/edh/edh-test/alice"]["value"])
    assert secret["token"] is None
    assert pai("whoami").exit_code == 3


# ---------------------------------------------------------------------------------------------------------
# scope documents, the fake's fidelity and the CLI wiring
# ---------------------------------------------------------------------------------------------------------

def _valid_for_edh(document: dict) -> bool:
    """EDH's own validation of a token's permissions (validate_permissions_structure)."""
    methods = {"GET", "POST", "PUT", "DELETE", "*"}
    allow = document.get("allow")
    if not isinstance(allow, dict) or not allow or set(document) - {"allow", "deny"}:
        return False
    for rules in (allow, document.get("deny") or {}):
        for path, verbs in rules.items():
            if not path.startswith("/api/") or not verbs or set(verbs) - methods:
                return False
    return True


def test_scope_documents_are_valid_exact_and_cover_the_commands():
    user = json.loads((SCOPES / "user.json").read_text())
    operator = json.loads((SCOPES / "operator.json").read_text())
    assert _valid_for_edh(user) and _valid_for_edh(operator)
    for document in (user, operator):
        wildcards = {p for p in document["allow"] if p.endswith("*")}
        assert wildcards <= {"/api/user/tokens/*", "/api/admin/tokens/*"}
        assert not any("*" in verbs for verbs in document["allow"].values())
        assert fake_edh.scope_allows(document, "POST", "/api/user/tokens") is False
    assert not any(p.startswith("/api/admin/") for p in user["allow"])
    assert fake_edh.scope_allows(user, "GET", "/api/admin/tokens") is False

    from pai.edh import cmd_doctor
    # command_scopes() sees the REQUIRED_SCOPES of loaded modules only; the CLI loads every command module.
    import importlib
    for name in ("cmd_eks", "cmd_install", "cmd_run", "cmd_runs", "cmd_pipeline", "cmd_image", "cmd_batch"):
        importlib.import_module(f"pai.edh.{name}")
    for command, endpoints in cmd_doctor.command_scopes().items():
        for method, path in endpoints:
            assert cmd_doctor.scope_allows(user, method, path), f"user.json misses {method} {path} ({command})"
    # Least privilege the other way round: every entry of the user scope is called by a command (the doctor's
    # own reads are in the table too), so the token can call only what the CLI uses.
    used = [(method, path.replace("{id}", "1")) for endpoints in cmd_doctor.command_scopes().values()
            for method, path in endpoints]
    for pattern, verbs in user["allow"].items():
        for verb in verbs:
            assert any(method == verb and cmd_doctor.path_matches(path, pattern) for method, path in used), \
                f"user.json allows {verb} {pattern}, which no command calls"
    for method, path in [("POST", "/api/dcv/session_sharing/grants"), ("POST", "/api/dcv/session_sharing/link"),
                         ("DELETE", "/api/dcv/session_sharing/grants/1"), ("GET", "/api/containers/batch/job"),
                         ("POST", "/api/dcv/session_sharing/connect")]:
        assert not fake_edh.scope_allows(user, method, path), f"user.json must not allow {method} {path}"
    for method, path in [("GET", "/api/ldap/sudo"), ("GET", "/api/ldap/user"), ("POST", "/api/ldap/user"),
                         ("DELETE", "/api/ldap/user"), ("GET", "/api/ldap/users"), ("PUT", "/api/ldap/group"),
                         ("POST", "/api/user/reset_password"), ("GET", "/api/admin/tokens"),
                         ("DELETE", "/api/admin/tokens/alice/7"), ("GET", "/api/user/tokens"),
                         ("DELETE", "/api/user/tokens/7")]:
        assert fake_edh.scope_allows(operator, method, path), f"operator.json misses {method} {path}"
    # One operator login covers every `pai edh admin` command that talks to EDH, the stack catalog included.
    try:
        from pai.edh import cmd_stack
    except ImportError:
        cmd_stack = None
    if cmd_stack is not None:
        for path, verbs in cmd_stack.ADMIN_STACK_SCOPE["allow"].items():
            for verb in verbs:
                assert fake_edh.scope_allows(operator, verb, path), f"operator.json misses {verb} {path}"
        for path, verbs in cmd_stack.ADMIN_STACK_SCOPE["deny"].items():
            assert operator["deny"].get(path) == verbs, f"operator.json must deny {verbs} {path} like the stack scope"


def test_scope_gaps_compares_like_edh():
    user = cmd_login.load_scope("user")
    assert cmd_login.scope_gaps(user, "user") == ([], [])
    missing, extra = cmd_login.scope_gaps({"allow": {"/api/*": ["*"]}, "deny": {"/api/user/tokens": ["POST"]}},
                                          "user")
    assert missing == [] and extra == ["* /api/*"]
    missing, _ = cmd_login.scope_gaps({"allow": {"/api/user/tokens": ["GET"]}}, "user")
    assert "GET /api/dcv/virtual_desktops/list" in missing
    assert cmd_login.scope_role(user) == "user" and cmd_login.scope_role({"allow": {}}) == "custom"


def test_the_fake_answers_with_the_live_token_list_shape(edh):
    live = json.loads((FIXTURES / "user_tokens_response.json").read_text())
    sample = live["message"][0]
    edh.add_user("alice", PASSWORD)
    token_id, _ = edh.issue_token("alice", {"allow": {"/api/user/tokens": ["GET"]}})
    edh.tokens[token_id]["last_used_at"] = fake_edh._now()
    fake = fake_edh.FakeEdh.entry(edh.tokens[token_id])
    assert set(fake) == set(sample)
    assert {k: type(v) for k, v in fake.items()} == {k: type(v) for k, v in sample.items()}
    shape = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")
    for key in ("expires_at", "last_used_at", "created_at"):
        assert shape.match(sample[key]) and shape.match(fake[key])
    view = cmd_login.token_view(sample)
    assert "last_used_ip" not in view and "permissions" not in view


def test_the_pai_cli_registers_the_identity_commands():
    from pai.commands import edh as edh_command

    edh_command.register(click.Group("pai"))
    group = edh_command.edh_group
    assert {"login", "whoami", "logout", "token"} <= set(group.commands)
    assert {"list", "renew", "scope"} <= set(group.commands["token"].commands)
    admin = group.commands["admin"]
    assert {"add", "list", "remove", "reset-password"} <= set(admin.commands["user"].commands)
    assert HEADER_USER and HEADER_TOKEN  # the fake EDH reads the client's header names


def test_the_onboarding_guide_shows_the_current_user_scope():
    guide = (Path(cmd_login.__file__).resolve().parents[2] / "edh-on-aws" / "docs" / "onboarding.md").read_text()
    block = guide.split("<summary>The user scope document", 1)[1].split("```json", 1)[1].split("```", 1)[0]
    assert json.loads(block) == cmd_login.load_scope("user")
    for option in ("--endpoint", "--cluster-id", "--tls-pin", "--token-stdin", "--role", "--store", "--from-csv",
                   "--password-file", "--revoke-tokens", "--keep-secrets"):
        assert option in guide
    assert "--deliver" not in guide and "/initial-password" not in guide, "initial passwords are never stored"


def test_remembered_portal_is_used_only_from_an_owner_only_state_file(pai, edh, env):
    login_alice(pai, edh, "--endpoint", edh.url, "--cluster-id", "edh-test")
    blank = EdhSettings(cluster_id=None, endpoint=None, user=None)
    again = pai("login", "--force", interactive=True, passwords=[PASSWORD], settings_override=blank)
    assert again.exit_code == 0, again.output
    assert "as alice" in again.stdout
    (env.state / "edh-test.json").chmod(0o644)
    refused = pai("login", "--user", "alice", "--force", interactive=True, passwords=[PASSWORD],
                  settings_override=blank)
    assert refused.exit_code == 2, refused.output
    assert "other users can access it" in refused.output and "portal URL is not set" in refused.output
    assert pai.state["prompts"] == [], "no password prompt for a portal taken from a file others can change"


# ---------------------------------------------------------------------------------------------------------
# sharing: EDH takes the user of sharing changes from the portal session, so the CLI signs in once per change
# ---------------------------------------------------------------------------------------------------------

BOB_PASSWORD = "Bob-Pass-1234+river"


def test_a_share_is_made_on_a_one_time_portal_session_and_the_token_alone_is_refused(pai, edh, env):
    login_alice(pai, edh)
    edh.add_user("bob", BOB_PASSWORD)
    desktop = edh.add_desktop("alice", "isaac01")
    edh.requests.clear()
    granted = pai("share", "grant", "isaac01", "--to", "bob", "--yes", "--json", interactive=True,
                  passwords=[PASSWORD])
    assert granted.exit_code == 0, granted.output
    [grant] = edh.grants.values()
    assert (grant["owner_username"], grant["guest_username"]) == ("alice", "bob")
    assert grant["session_id"] == desktop["broker_session_id"] and grant["owner_override_sent"] is False
    [create] = edh.calls("POST", "/api/dcv/session_sharing/grants")
    assert create.edh_headers() == [] and create.cookie("session"), "the change runs on the session, not the token"
    assert [(r.method, r.path) for r in edh.requests][-5:] == [
        ("GET", "/ping"), ("POST", "/auth"), ("GET", "/"), ("POST", "/api/dcv/session_sharing/grants"),
        ("GET", "/ping")]
    assert edh.sessions == {}, "the portal session is ended"
    assert pai.state["prompts"] == ["EDH password for alice: "]
    for secret in (PASSWORD, "FAKE-GUEST-CONNECTION-TOKEN", *edh.issued_sessions):
        assert secret not in granted.output and secret not in everything_written(env)
    assert json.loads(granted.stdout)["data"]["grant_id"] == grant["pk"]

    # Why the session: EDH refuses the same change for a token caller, even with a broad token.
    from pai.edh.client import EdhAuthError, EdhClient
    _, broad = edh.issue_token("alice", {"allow": {"/api/*": ["*"]}}, name="broad")
    client = EdhClient(pai.settings, cmd_login.MemoryStore(credentials.TokenRecord(user="alice", token=broad)),
                       auto_renew=False)
    with pytest.raises(EdhAuthError) as refused:
        client.request("POST", "/api/dcv/session_sharing/grants", json={
            "session_id": desktop["broker_session_id"], "guest_username": "bob",
            "profile_id": edh.profiles[0]["pk"], "expires_at": "2099-01-01T00:00:00.000Z"})
    assert refused.value.status == 403 and "Only the session owner" in refused.value.message

    revoked = pai("share", "revoke", grant["pk"], "--yes", interactive=True, passwords=[PASSWORD])
    assert revoked.exit_code == 0, revoked.output
    assert edh.grants[grant["pk"]]["status"] == "REVOKED" and edh.grants[grant["pk"]]["revoked_by"] == "alice"


def test_a_guest_opens_a_received_share_through_a_portal_session(pai, edh, env, monkeypatch):
    login_alice(pai, edh)
    edh.add_user("bob", BOB_PASSWORD)
    bobs = edh.add_desktop("bob", "bobs01")
    edh.grants["00000000-0000-4000-8000-0000000000c9"] = {
        "pk": "00000000-0000-4000-8000-0000000000c9", "session_id": bobs["broker_session_id"],
        "owner_username": "bob", "guest_username": "alice", "profile_id": edh.profiles[0]["pk"],
        "profile_name": "View Only", "permissions": ["display"], "status": "ACTIVE",
        "expires_at": "2099-01-01T00:00:00.000Z"}
    opened = []
    monkeypatch.setattr(cmd_share, "_open_browser", opened.append)
    result = pai("share", "link", "00000000-0000-4000-8000-0000000000c9", interactive=True, passwords=[PASSWORD])
    assert result.exit_code == 0, result.output
    assert opened and "FAKE-GUEST-LINK-TOKEN" in opened[0] and "FAKE-GUEST-LINK-TOKEN" not in result.output
    assert edh.calls("POST", "/api/dcv/session_sharing/link")[0].edh_headers() == []


def test_sharing_refuses_other_users_desktops_and_shares_before_any_sign_in(pai, edh, env):
    login_alice(pai, edh)
    edh.add_user("bob", BOB_PASSWORD)
    edh.add_desktop("bob", "bobs01")
    edh.grants["00000000-0000-4000-8000-0000000000ca"] = {
        "pk": "00000000-0000-4000-8000-0000000000ca", "session_id": "x", "owner_username": "bob",
        "guest_username": "carol", "status": "ACTIVE", "expires_at": "2099-01-01T00:00:00.000Z"}
    edh.requests.clear()
    foreign = pai("share", "grant", "bobs01", "--to", "carol", "--yes", interactive=True, passwords=[PASSWORD])
    assert foreign.exit_code == 4
    other = pai("share", "revoke", "00000000-0000-4000-8000-0000000000ca", "--yes", interactive=True,
                passwords=[PASSWORD])
    assert other.exit_code == 4
    assert edh.calls("POST", "/auth") == [] and pai.state["prompts"] == [], "no password for what is not yours"
    no_terminal = pai("share", "grant", "bobs01", "--to", "carol", "--yes")
    assert no_terminal.exit_code == 4 and edh.calls("POST", "/auth") == []
