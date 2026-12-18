"""Tests for `pai edh admin user` (operator onboarding and offboarding) against a fake EDH 26.11.0.

What they pin down: onboarding in two commands end to end, the initial password delivered exactly once (on
the terminal, or into a new owner-only file outside the repository) and never stored in AWS or written into
output, logs, JSON or any other file, the refusal of operator commands without an administrator's operator
token, CSV parsing and idempotent bulk runs, removal only after confirmation (tokens, account, token secret),
existing directories and password resets.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import shlex
import stat
import sys
from pathlib import Path

import pytest

from pai.edh import cmd_login, cmd_users
from pai.edh.config import EdhSettings

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "i8"
ALICE_PASSWORD = "Alice-Pass-77+lake"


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
OPS_PASSWORD, everything_written = harness.OPS_PASSWORD, harness.everything_written

WRITES = {("POST", "/api/ldap/user"), ("DELETE", "/api/ldap/user"), ("PUT", "/api/ldap/group"),
          ("POST", "/api/user/reset_password")}


@pytest.fixture
def operator(pai, edh, monkeypatch):
    """The EDH operator, logged in with the operator role; the terminal check answers yes."""
    edh.add_user("ops", OPS_PASSWORD, sudo=True)
    result = pai("login", "--user", "ops", "--role", "operator", interactive=True, passwords=[OPS_PASSWORD])
    assert result.exit_code == 0, result.output
    monkeypatch.setattr(cmd_users, "_terminal_out", lambda: True)
    edh.requests.clear()
    return pai


def writes(edh) -> list:
    return [(r.method, r.path) for r in edh.requests if (r.method, r.path) in WRITES]


def password_file_lines(path) -> dict:
    """``{user: password}`` from a password file; checks that it is owner-only."""
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    rows = [line for line in path.read_text().splitlines() if line and not line.startswith("#")]
    assert rows[0] == "user,password"
    return dict(row.split(",", 1) for row in rows[1:])


def printed_password(output: str, user: str) -> str:
    marker = f"Initial password of {user} (shown once, not stored): "
    lines = [line for line in output.splitlines() if line.startswith(marker)]
    assert len(lines) == 1, output
    return lines[0][len(marker):]


# ---------------------------------------------------------------------------------------------------------
# onboarding
# ---------------------------------------------------------------------------------------------------------

def test_onboarding_in_two_commands(operator, edh, env, caplog):
    caplog.set_level(logging.DEBUG)
    added = operator("admin", "user", "add", "alice", "--email", "alice@example.com", "--first", "Alice",
                     "--last", "Example")
    assert added.exit_code == 0, added.output
    password = printed_password(added.stdout, "alice")
    assert edh.users["alice"]["password"] == password and edh.users["alice"]["sudo"] is False
    assert "alice" in edh.groups["pai-users"]
    assert cmd_users.DS_COMPLEXITY_RE.search(password) and "alice" not in password.lower()
    assert added.output.count(password) == 1, "the password is shown exactly once"
    assert password not in caplog.text and password not in everything_written(env)
    create = edh.calls("POST", "/api/ldap/user")[0].form()
    assert create["user"] == "alice" and create["sudoers"] == "0" and create["email"] == "alice@example.com"
    assert create["first_name"] == "Alice" and create["last_name"] == "Example" and create["shell"] == "/bin/bash"

    # The operator's output carries the one command the new user runs; it contains no secret.
    [command] = [line.strip() for line in added.stdout.splitlines() if line.strip().startswith("pai edh login")]
    assert command == (f"pai edh login --user alice --endpoint {edh.url} --cluster-id edh-test "
                       f"--tls-pin {operator.settings.tls_pin_sha256}")
    env.other_machine("alices-laptop")  # the new user signs in on her own computer, with no configuration
    blank = EdhSettings(cluster_id=None, endpoint=None, user=None)
    login = operator(*shlex.split(command)[2:], interactive=True, passwords=[password], settings_override=blank)
    assert login.exit_code == 0, login.output
    [token] = edh.active_tokens("alice")
    assert token["permissions"] == cmd_login.load_scope("user")
    whoami = operator("whoami", "--json", settings_override=blank)
    assert whoami.exit_code == 0, whoami.output
    assert json.loads(whoami.stdout)["data"]["user"] == "alice"
    again = operator("login", interactive=True, passwords=[password], settings_override=blank)
    assert again.exit_code == 0 and "Already logged in to edh-test as alice" in again.stdout


def test_initial_password_into_a_new_owner_only_file_and_never_into_aws(operator, edh, env, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    env.enable_aws()  # AWS credentials are at hand, and still nothing goes to Secrets Manager
    target = tmp_path / "handover" / "initial.csv"
    target.parent.mkdir()
    result = operator("admin", "user", "add", "bob", "--email", "bob@example.com", "--password-file", target,
                      "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    [entry] = doc["data"]["users"]
    assert entry["status"] == "created" and entry["password_delivery"] == {"method": "file", "path": str(target)}
    assert doc["data"]["password_file"] == str(target)
    assert password_file_lines(target) == {"bob": edh.users["bob"]["password"]}
    password = edh.users["bob"]["password"]
    assert password not in result.output and password not in caplog.text
    assert env.sm.secrets == {}, "initial passwords are never stored in AWS"
    assert {call for call, _ in env.sm.calls} <= {"get_secret_value"}  # only the lookup of the operator's token
    assert "Next steps for bob" not in result.stdout  # JSON mode prints one document only


def test_the_password_file_must_be_new_and_outside_the_repository(operator, edh, tmp_path):
    existing = tmp_path / "old.csv"
    existing.write_text("keep me\n")
    inside = cmd_users.REPOSITORY_ROOT / "edh-initial-passwords.csv"
    for target, message in [(existing, "already exists"), (inside, "inside this repository"),
                            (tmp_path / "missing" / "x.csv", "does not exist")]:
        result = operator("admin", "user", "add", "dave", "--email", "dave@example.com", "--password-file", target)
        assert result.exit_code == 2 and message in result.output, result.output
        assert writes(edh) == [] and "dave" not in edh.users
    assert existing.read_text() == "keep me\n" and not inside.exists()
    if os.name != "nt":  # never through a symbolic link either
        link = tmp_path / "link.csv"
        link.symlink_to(tmp_path / "elsewhere.csv")
        result = operator("admin", "user", "add", "dave", "--email", "dave@example.com", "--password-file", link)
        assert result.exit_code == 2 and not (tmp_path / "elsewhere.csv").exists() and writes(edh) == []


@pytest.mark.parametrize("terminal, extra", [(False, ()), (True, ("--json",))])
def test_printing_the_password_needs_an_interactive_terminal(operator, edh, monkeypatch, terminal, extra):
    monkeypatch.setattr(cmd_users, "_terminal_out", lambda: terminal)
    result = operator("admin", "user", "add", "dave", "--email", "dave@example.com", *extra)
    assert result.exit_code == 2, result.output
    assert "--password-file" in result.output
    assert writes(edh) == [] and "dave" not in edh.users


def test_existing_user_is_left_alone(operator, edh):
    edh.add_user("alice", ALICE_PASSWORD)
    result = operator("admin", "user", "add", "alice", "--email", "alice@example.com")
    assert result.exit_code == 0, result.output
    assert "alice already exists; nothing was changed" in result.output
    assert "Initial password of alice" not in result.output and "Next steps" not in result.output
    assert writes(edh) == [] and edh.users["alice"]["password"] == ALICE_PASSWORD


def test_sudo_and_groups_and_soft_errors(operator, edh, env, monkeypatch):
    edh.soft_create_errors = True
    result = operator("admin", "user", "add", "erin", "--email", "erin@example.com", "--sudo", "--group",
                      "pai-viewers", "--group", "missing-group", input="y\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert edh.users["erin"]["sudo"] is True
    assert "erin" in edh.groups["pai-viewers"] and "erin" not in edh.groups["pai-users"]
    assert "EDH created erin but reported" in result.output
    assert "could not add erin to group missing-group" in result.output
    printed_password(result.stdout, "erin")


def test_a_failed_create_leaves_no_password_file(operator, edh, env, tmp_path):
    edh.external_directory = True
    target = tmp_path / "initial.csv"
    result = operator("admin", "user", "add", "frank", "--email", "frank@example.com", "--password-file", target,
                      "--json")
    assert result.exit_code == 5, result.output
    doc = json.loads(result.stdout)
    assert doc["data"]["users"][0]["status"] == "failed" and doc["data"]["password_file"] is None
    assert "existing directory" in doc["data"]["users"][0]["error"]
    assert not target.exists(), "a file without a password is removed again"


# ---------------------------------------------------------------------------------------------------------
# operator commands refuse anyone who is not an EDH administrator with an operator token
# ---------------------------------------------------------------------------------------------------------

ADMIN_COMMANDS = [
    ("admin", "user", "add", "zoe", "--email", "zoe@example.com"),
    ("admin", "user", "add", "--from-csv", str(FIXTURES / "users.csv"), "--yes"),
    ("admin", "user", "list"),
    ("admin", "user", "remove", "alice", "--yes"),
    ("admin", "user", "reset-password", "alice", "--yes"),
]


@pytest.mark.parametrize("who", ["user-scope-token-of-an-admin", "operator-scope-token-of-a-non-admin",
                                 "not-logged-in"])
@pytest.mark.parametrize("command", ADMIN_COMMANDS, ids=lambda c: " ".join(c[2:4]))
def test_operator_commands_are_refused_without_an_administrators_operator_token(pai, edh, env, monkeypatch,
                                                                                who, command):
    monkeypatch.setattr(cmd_users, "_terminal_out", lambda: True)
    edh.add_user("alice", ALICE_PASSWORD)
    if who == "user-scope-token-of-an-admin":
        edh.add_user("ops", OPS_PASSWORD, sudo=True)
        assert pai("login", "--user", "ops", interactive=True, passwords=[OPS_PASSWORD]).exit_code == 0
    elif who == "operator-scope-token-of-a-non-admin":
        edh.add_user("mallory", OPS_PASSWORD)
        _, token = edh.issue_token("mallory", cmd_login.load_scope("operator"), name="portal")
        assert pai("login", "--user", "mallory", "--token-stdin", input=token + "\n").exit_code == 0
    edh.requests.clear()
    result = pai(*command)
    assert result.exit_code == 3, result.output
    assert "--role operator" in result.output
    assert writes(edh) == [], "nothing may be written for a refused operator"
    assert "zoe" not in edh.users and "alice" in edh.users


def test_an_administrators_operator_token_is_accepted(operator, edh):
    edh.add_user("alice", ALICE_PASSWORD)
    result = operator("admin", "user", "list", "--json")
    assert result.exit_code == 0, result.output
    users = {row["user"] for row in json.loads(result.stdout)["data"]["users"]}
    assert users == {"ops", "alice"}
    assert "dc=" not in result.output, "directory DNs are not printed"
    search = operator("admin", "user", "list", "--query", "ali")
    assert search.exit_code == 0 and "alice" in search.stdout and "ops" not in search.stdout
    assert operator("admin", "user", "list", "--query", "a").exit_code == 2


# ---------------------------------------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------------------------------------

def test_csv_parsing_of_the_example_file():
    specs, errors = cmd_users.parse_users_csv((FIXTURES / "users.csv").read_text())
    assert errors == []
    assert [(s.user, s.email, s.first_name, s.last_name, s.sudo, s.groups, s.line) for s in specs] == [
        ("alice", "alice@example.com", "Alice", "Example", False, ("pai-users",), 3),
        ("bob", "bob@example.com", "Mary Ann", "Example", False, ("pai-users", "pai-viewers"), 4),
        ("carol", "carol@example.com", None, None, True, ("pai-users",), 6),
    ]


@pytest.mark.parametrize("text, expected", [
    ("", "empty"),
    ("# only a comment\n\n", "empty"),
    ("user,email\n", "lists no users"),
    ("user,emial\nalice,alice@example.com\n", "unknown column(s) emial"),
    ("user,first_name\nalice,Alice\n", "missing column(s) email"),
    ("user,email,user\na,b,c\n", "repeated column(s) user"),
    ("user,email\n-alice,alice@example.com\n", "line 2: invalid user name"),
    ("user,email\nalice,not-an-email\n", "line 2: invalid email address"),
    ("user,email,sudo\nalice,alice@example.com,maybe\n", "sudo must be yes or no"),
    ("user,email,first_name\nalice,alice@example.com,\"Smith, John\"\n", "invalid first name"),
    ("user,email,groups\nalice,alice@example.com,pai users!\n", "invalid group name"),
    ("user,email\nalice,alice@example.com,extra\n", "3 values for 2 columns"),
    ("user,email\nalice,a@example.com\nALICE,b@example.com\n", "line 3: alice is already listed on line 2"),
    ("user,email\n\"alice,alice@example.com\n", "line 2:"),
])
def test_csv_parsing_errors(text, expected):
    specs, errors = cmd_users.parse_users_csv(text)
    assert specs == [] or errors
    assert any(expected in e for e in errors), errors


def test_csv_header_aliases_and_default_groups():
    specs, errors = cmd_users.parse_users_csv("Username,Mail,Given Name,Surname,Admin\nann,ann@example.com,Ann,Lee,1\n",
                                              default_groups=("team-a",))
    assert errors == [] and specs[0].first_name == "Ann" and specs[0].last_name == "Lee"
    assert specs[0].sudo is True and specs[0].groups == ("team-a",)


def test_bulk_add_from_csv_is_confirmed_and_idempotent(operator, edh, env, tmp_path):
    csv_file = str(FIXTURES / "users.csv")
    target = tmp_path / "team-passwords.csv"
    unconfirmed = operator("admin", "user", "add", "--from-csv", csv_file, "--password-file", target)
    assert unconfirmed.exit_code == 2 and writes(edh) == [] and not target.exists()

    first = operator("admin", "user", "add", "--from-csv", csv_file, "--password-file", target, "--yes", "--json")
    assert first.exit_code == 0, first.output
    results = {r["user"]: r for r in json.loads(first.stdout)["data"]["users"]}
    assert {u: r["status"] for u, r in results.items()} == {"alice": "created", "bob": "created", "carol": "created"}
    assert edh.users["carol"]["sudo"] is True and "bob" in edh.groups["pai-viewers"]
    passwords = password_file_lines(target)
    assert passwords == {user: edh.users[user]["password"] for user in ("alice", "bob", "carol")}
    assert not any(password in first.output for password in passwords.values())

    edh.requests.clear()
    again_file = tmp_path / "again.csv"
    again = operator("admin", "user", "add", "--from-csv", csv_file, "--password-file", again_file, "--yes", "--json")
    assert again.exit_code == 0
    assert {r["status"] for r in json.loads(again.stdout)["data"]["users"]} == {"exists"}
    assert writes(edh) == [] and not again_file.exists()


def test_bulk_add_with_an_invalid_row_creates_nothing(operator, edh, tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("user,email\ngood,good@example.com\nbad user,bad@example.com\n")
    result = operator("admin", "user", "add", "--from-csv", str(bad), "--yes")
    assert result.exit_code == 2 and "line 3" in result.output
    assert edh.requests == [], "the file is checked before any EDH call"


def test_bulk_add_prints_each_password_once_on_the_terminal(operator, edh, tmp_path):
    team = tmp_path / "team.csv"
    team.write_text("user,email\ngina,gina@example.com\nhank,hank@example.com\n")
    result = operator("admin", "user", "add", "--from-csv", str(team), "--yes")
    assert result.exit_code == 0, result.output
    for user in ("gina", "hank"):
        assert printed_password(result.stdout, user) == edh.users[user]["password"]
    assert "Next steps for each new user" in result.stdout


# ---------------------------------------------------------------------------------------------------------
# offboarding
# ---------------------------------------------------------------------------------------------------------

def _offboarding_setup(edh, env):
    env.enable_aws()
    edh.add_user("alice", ALICE_PASSWORD)
    tokens = [edh.issue_token("alice", cmd_login.load_scope("user"))[0] for _ in range(2)]
    env.sm.create_secret(Name="physical-ai/edh/edh-test/alice", SecretString="{}")  # her token secret
    return tokens


def test_remove_needs_confirmation(operator, edh, env):
    tokens = _offboarding_setup(edh, env)
    for kwargs in ({}, {"input": "n\n", "interactive": True}):
        result = operator("admin", "user", "remove", "alice", **kwargs)
        assert result.exit_code in (1, 2), result.output
        assert "alice" in edh.users and all(not edh.tokens[t]["revoked"] for t in tokens)
        assert len(env.sm.secrets) == 1 and writes(edh) == []
    prompt = operator("admin", "user", "remove", "alice", input="n\n", interactive=True)
    assert "revoke 2 EDH API token(s) of alice" in prompt.output
    assert "delete the AWS Secrets Manager secret physical-ai/edh/edh-test/alice" in prompt.output


def test_remove_revokes_tokens_deletes_the_account_and_the_secrets(operator, edh, env):
    tokens = _offboarding_setup(edh, env)
    result = operator("admin", "user", "remove", "alice", input="y\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert "alice" not in edh.users
    assert all(edh.tokens[t]["revoked"] for t in tokens)
    assert env.sm.secrets == {}
    assert [(r.method, r.path) for r in edh.requests if r.method == "DELETE"] == [
        ("DELETE", f"/api/admin/tokens/alice/{tokens[0]}"), ("DELETE", f"/api/admin/tokens/alice/{tokens[1]}"),
        ("DELETE", "/api/ldap/user")]
    assert "desktops" in result.stdout


def test_remove_keep_secrets_and_existing_directory(operator, edh, env):
    tokens = _offboarding_setup(edh, env)
    edh.external_directory = True
    result = operator("admin", "user", "remove", "alice", "--keep-secrets", "--yes", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["data"]["user_deleted"] is False and sorted(doc["data"]["revoked_token_ids"]) == sorted(tokens)
    assert any("directory itself" in w for w in doc["warnings"])
    assert "alice" in edh.users and len(env.sm.secrets) == 1


def test_remove_refuses_yourself_and_unknown_users(operator, edh):
    assert operator("admin", "user", "remove", "ops", "--yes").exit_code == 2
    assert "ops" in edh.users
    unknown = operator("admin", "user", "remove", "nobody", "--yes")
    assert unknown.exit_code == 4 and writes(edh) == []


def test_remove_revokes_tokens_of_a_user_already_gone_from_the_directory(operator, edh, env):
    token_id, _ = edh.issue_token("ghost", cmd_login.load_scope("user"))
    result = operator("admin", "user", "remove", "ghost", "--yes")
    assert result.exit_code == 0, result.output
    assert edh.tokens[token_id]["revoked"] is True and writes(edh) == []


# ---------------------------------------------------------------------------------------------------------
# password reset
# ---------------------------------------------------------------------------------------------------------

def test_reset_password_needs_confirmation(operator, edh):
    edh.add_user("alice", ALICE_PASSWORD)
    result = operator("admin", "user", "reset-password", "alice")
    assert result.exit_code == 2 and edh.users["alice"]["password"] == ALICE_PASSWORD and writes(edh) == []


def test_reset_password_printed_once_and_tokens_kept(operator, edh):
    edh.add_user("alice", ALICE_PASSWORD)
    token_id, _ = edh.issue_token("alice", cmd_login.load_scope("user"))
    result = operator("admin", "user", "reset-password", "alice", input="y\n", interactive=True)
    assert result.exit_code == 0, result.output
    password = printed_password(result.stdout, "alice")
    assert edh.users["alice"]["password"] == password != ALICE_PASSWORD
    assert edh.tokens[token_id]["revoked"] is False


def test_reset_password_into_a_file_and_revoke_tokens(operator, edh, env, tmp_path):
    env.enable_aws()
    edh.add_user("alice", ALICE_PASSWORD)
    token_id, _ = edh.issue_token("alice", cmd_login.load_scope("user"))
    target = tmp_path / "alice.csv"
    result = operator("admin", "user", "reset-password", "alice", "--password-file", target, "--revoke-tokens",
                      "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert password_file_lines(target) == {"alice": edh.users["alice"]["password"]}
    assert edh.users["alice"]["password"] not in result.output and env.sm.secrets == {}
    assert edh.tokens[token_id]["revoked"] is True
    doc = json.loads(result.stdout)["data"]
    assert doc["revoked_token_ids"] == [token_id] and doc["password_delivery"]["method"] == "file"


def test_a_failed_reset_leaves_no_password_file(operator, edh, tmp_path):
    target = tmp_path / "ghost.csv"
    result = operator("admin", "user", "reset-password", "ghost", "--password-file", target, "--yes")
    assert result.exit_code == 4 and not target.exists() and writes(edh) == []


def test_reset_password_of_an_unknown_user(operator, edh):
    result = operator("admin", "user", "reset-password", "nobody", "--yes")
    assert result.exit_code == 4 and writes(edh) == []


# ---------------------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------------------

def test_generated_passwords_meet_edh_rules_and_avoid_names():
    seen = set()
    for _ in range(500):
        password = cmd_users.generate_password("john.smith", "John", "Smith")
        assert len(password) == cmd_users.PASSWORD_LENGTH and cmd_users.DS_COMPLEXITY_RE.search(password)
        lowered = password.lower()
        assert "john" not in lowered and "smith" not in lowered
        assert not set(password) & set("0O1lI\"'`$\\ ,;&|<>")
        seen.add(password)
    assert len(seen) == 500


@pytest.mark.parametrize("value, ok", [("a@example.com", True), ("Ann Lee <a@example.com>", False),
                                       ("no-at-sign", False), ("a@b@c", False), ("", False)])
def test_email_validation(value, ok):
    assert cmd_users.valid_email(value) is ok
