"""`pai edh share`: offline tests with a fake EDH client (fixtures in fixtures/i2/) and a fake portal session.

The CLI shares only the caller's own desktops, revokes only shares of those desktops or shares the caller
received, and never prints the guest's connection credential. EDH 26.11.0 takes the user of sharing changes
from a portal session, so the reads run with the token and the change itself runs on a one-time portal
session (password prompt, sign-in, one call, sign-out); ``--portal`` opens the portal page instead. The same
flow runs over real HTTPS against the fake EDH in test_login.py's sharing tests.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "fixtures" / "i2"))

from i2_fakes import (  # noqa: E402,F401 - test support next to the fixtures; isolated is used below
    BROKER, LIST, U1, U2, U_FOREIGN, answer, assert_absent, base_edh, desktops, doc, isolated, listing, load, run,
)
from pai.edh import cmd_desktop, cmd_login, cmd_share  # noqa: E402

pytestmark = pytest.mark.usefixtures("isolated")
PASSWORD = "Portal-Pass-42@share"
GRANTS = "/api/dcv/session_sharing/grants"
PROFILES = "/api/dcv/session_sharing/profiles"
USERS = "/api/dcv/session_sharing/users/search"
LINK = "/api/dcv/session_sharing/link"
SHARED_TO_ME = "/api/dcv/session_sharing/shared_to_me"
G_MINE = "00000000-0000-4000-8000-0000000000c1"      # isaac01 shared with asmith
G_RECEIVED = "00000000-0000-4000-8000-0000000000c2"  # asmith's desktop shared with jdoe
G_OTHER = "00000000-0000-4000-8000-0000000000cf"     # neither
SECRETS = ("FAKE-GUEST-CONNECTION-TOKEN", "FAKE-GUEST-LINK-TOKEN", "FAKE-DCV-AUTHTOKEN", "connection_token", BROKER)


def grants_reply(params=None, **_):
    params = params or {}
    if not params.get("session_id") and not params.get("guest_username"):
        return answer("live_sharing_grants_nofilter_400.json")  # EDH needs a filter (live answer)
    if params.get("session_id") == BROKER:
        return answer("sharing_grants_session.json")
    if params.get("guest_username") == "jdoe":
        return answer("sharing_grants_with_me.json")
    raise AssertionError(f"the CLI asked for grants it does not own: {params}")


def test_edh_needs_a_grants_filter_and_the_cli_always_sends_one():
    refusal = grants_reply(params={})
    assert refusal.status == 400 and refusal.exit_code == 2 and "required" in refusal.message
    fake = share_edh()
    assert run(fake, "share", "list").exit_code == 0
    assert all(c["params"].get("session_id") or c["params"].get("guest_username") for c in fake.sent("GET", GRANTS))


def share_edh():
    fake = base_edh()
    fake.on("GET", PROFILES, answer("live_sharing_profiles.json"))
    fake.on("GET", GRANTS, grants_reply)
    fake.on("GET", USERS, answer("sharing_users_search.json"))
    fake.on("POST", GRANTS, answer("sharing_grant_created.json"))
    fake.on("DELETE", f"{GRANTS}/{G_MINE}", "Grant revoked")
    fake.on("DELETE", f"{GRANTS}/{G_RECEIVED}", "Grant revoked")
    fake.on("POST", LINK, answer("sharing_link.json"))
    fake.on("GET", SHARED_TO_ME, answer("live_sharing_shared_to_me_500.json"))
    return fake


def assert_no_secrets(result):
    assert_absent(result, SECRETS + (PASSWORD,))


class FakePortal:
    """Stands in for cmd_login.PortalSession: the one-time sign-in and the sharing calls made on it."""

    def __init__(self):
        self.answers = {("POST", GRANTS): load("sharing_grant_created.json")["response"],
                        ("DELETE", f"{GRANTS}/{G_MINE}"): {"status": 200, "body": {"success": True,
                                                                                   "message": "Grant revoked"}},
                        ("DELETE", f"{GRANTS}/{G_RECEIVED}"): {"status": 200, "body": {"success": True,
                                                                                       "message": "Grant revoked"}},
                        ("POST", LINK): load("sharing_link.json")["response"]}
        self.calls, self.bodies, self.passwords, self.sessions, self.closed = [], [], [], [], 0

    def __call__(self, settings):  # the factory cmd_share._portal_session
        self.sessions.append(settings)
        return self

    def check(self):
        self.calls.append(("GET", "/ping"))

    def authenticate(self, user, read_password, inv):
        self.passwords.append(read_password(f"EDH password for {user}: "))
        self.calls.append(("POST", "/auth"))
        return {"success": True, "user": user, "sudoers": False}

    def open_api_access(self):
        self.calls.append(("GET", "/"))

    def request(self, method, path, form=None, body=None):
        self.calls.append((method, path))
        self.bodies.append(body)
        reply = self.answers[(method, path)]
        return cmd_login.Reply(reply["status"], {"Content-Type": "application/json"},
                               json.dumps(reply["body"]).encode())

    def refuse(self, method, path, status, message):
        self.answers[(method, path)] = {"status": status, "body": {"success": False, "message": message}}

    def close(self):
        self.closed += 1

    def changes(self):
        return [c for c in self.calls if c not in (("GET", "/ping"), ("POST", "/auth"), ("GET", "/"))]


@pytest.fixture
def portal(monkeypatch):
    """A terminal with the user's EDH password at hand, and the fake portal session."""
    fake = FakePortal()
    monkeypatch.setattr(cmd_share, "_portal_session", fake)
    monkeypatch.setattr(cmd_login, "_interactive", lambda: True)
    monkeypatch.setattr(cmd_login, "_read_password", lambda prompt: PASSWORD)
    fake.opened = []
    monkeypatch.setattr(cmd_share, "_open_browser", fake.opened.append)
    return fake


# ------------------------------------------------------------------------------------------- reads

def test_profiles_come_from_edh_live_answer():
    result = run(share_edh(), "share", "profiles", "--json")
    assert result.exit_code == 0
    names = [p["name"] for p in doc(result)["data"]["profiles"]]
    assert names == ["View Only", "Collaborate", "Full Control"]


def test_list_asks_only_for_the_users_own_desktops_and_the_users_own_guest_shares():
    fake = share_edh()
    result = run(fake, "share", "list", "--json")
    assert result.exit_code == 0, result.stderr
    data = doc(result)["data"]
    assert [g["grant_id"] for g in data["shared_by_me"]] == [G_MINE]
    assert data["shared_by_me"][0]["desktop"] == "isaac01" and data["shared_by_me"][0]["guest"] == "asmith"
    assert [g["owner"] for g in data["shared_with_me"]] == ["asmith"]
    queried = [c["params"] for c in fake.sent("GET", GRANTS)]
    assert {"session_id": BROKER, "status": "ACTIVE"} in queried
    assert {"guest_username": "jdoe", "status": "ACTIVE"} in queried
    assert len(queried) == 2  # review01 and pinned01 have no shares, so they are not queried
    assert fake.sent("GET", SHARED_TO_ME) == []  # needs a portal session in EDH 26.11.0 (live: HTTP 500)
    assert_no_secrets(result)


def test_list_for_one_desktop_and_the_text_view():
    fake = share_edh()
    result = run(fake, "share", "list", "isaac01")
    assert result.exit_code == 0
    assert "Shared by you:" in result.stdout and G_MINE in result.stdout and "Shared with you:" not in result.stdout
    assert all(c["params"].get("session_id") == BROKER for c in fake.sent("GET", GRANTS))


def test_live_empty_guest_list():
    fake = share_edh()
    fake.on("GET", GRANTS, lambda params=None, **_: answer("live_sharing_grants_guest.json"))
    result = run(fake, "share", "list", "--with-me", "--json")
    assert result.exit_code == 0 and doc(result)["data"]["shared_with_me"] == []


# ------------------------------------------------------------------------------------------- grant

def test_grant_makes_the_change_on_a_one_time_portal_session_without_an_owner(portal):
    fake = share_edh()
    result = run(fake, "share", "grant", "isaac01", "--to", "asmith", "--for", "2h", "--yes", "--json")
    assert result.exit_code == 0, result.stderr
    assert fake.sent("POST", GRANTS) == [], "the token never makes the change: EDH refuses token callers"
    assert portal.calls == [("GET", "/ping"), ("POST", "/auth"), ("GET", "/"), ("POST", GRANTS)]
    assert portal.passwords == [PASSWORD] and portal.closed == 1, "one prompt, and the session is always ended"
    assert portal.sessions[0].endpoint == "https://edh.example.com"  # the origin of the token calls
    [payload] = portal.bodies
    assert payload["session_id"] == BROKER and payload["guest_username"] == "asmith"
    assert payload["profile_id"] == "00000000-0000-4000-8000-000000000a01"   # View Only is the default
    assert payload["unsupervised"] is False and "owner_username" not in payload and "on_behalf_of" not in payload
    assert payload["expires_at"].endswith(":00.000Z") and int(payload["expires_at"][14:16]) % 15 == 0
    data = doc(result)["data"]
    assert data["grant_id"] == "00000000-0000-4000-8000-0000000000c3" and "connection_token" not in data
    assert_no_secrets(result)


def test_sharing_changes_without_a_terminal_point_to_the_portal_and_send_nothing():
    fake = share_edh()
    result = run(fake, "share", "grant", "isaac01", "--to", "asmith", "--yes")
    assert result.exit_code == 2 and "in a terminal" in result.stderr and "--portal" in result.stderr
    assert fake.writes() == []


def test_portal_option_opens_the_portal_page_and_handles_no_credential(portal):
    fake = share_edh()
    result = run(fake, "share", "grant", "isaac01", "--to", "asmith", "--portal")
    assert result.exit_code == 0, result.stderr
    assert portal.calls == [] and portal.passwords == [] and fake.writes() == []
    assert portal.opened == ["https://edh.example.com/virtual_desktops"]
    assert "Share isaac01 with asmith" in result.stdout
    as_json = run(fake, "share", "revoke", G_MINE, "--portal", "--json")
    assert as_json.exit_code == 0 and doc(as_json)["data"]["portal_url"].endswith("/virtual_desktops")
    assert doc(as_json)["data"]["opened"] is False and portal.calls == []  # --json never opens a browser


def test_grant_refusal_by_edh_points_to_the_portal(portal):
    fake = share_edh()
    portal.refuse("POST", GRANTS, 403, "Only the session owner or an admin can create shares")
    result = run(fake, "share", "grant", "isaac01", "--to", "asmith", "--yes")
    assert result.exit_code == 3
    assert "EDH refused to create the share" in result.stderr
    assert "https://edh.example.com/virtual_desktops" in result.stderr and "--portal" in result.stderr
    assert portal.closed == 1


def test_a_wrong_password_ends_the_attempt_without_a_change(portal, monkeypatch):
    def refuse(user, read_password, inv):
        read_password("EDH password for jdoe: ")
        raise cmd_login.Failure(3, "EDH did not accept the user name or password (3 attempts)")

    monkeypatch.setattr(portal, "authenticate", refuse)
    result = run(share_edh(), "share", "grant", "isaac01", "--to", "asmith", "--yes")
    assert result.exit_code == 3 and "did not accept" in result.stderr
    assert portal.changes() == [] and portal.closed == 1


def test_grant_for_another_users_desktop_is_refused_before_any_sharing_call(portal):
    fake = share_edh()
    result = run(fake, "share", "grant", "--uuid", U_FOREIGN, "--to", "asmith", "--yes")
    assert result.exit_code == 4
    assert [c["path"] for c in fake.calls] == [LIST]
    assert portal.calls == [] and portal.passwords == [], "no password prompt for a desktop that is not yours"


@pytest.mark.parametrize("args, code, message", [
    (["isaac01", "--to", "jdoe"], 2, "yourself"),
    (["isaac01", "--to", "bad name"], 2, "not a valid EDH user name"),
    (["isaac01", "--to", "asmith", "--for", "9h"], 2, "between 15m and 8h"),
    (["isaac01", "--to", "asmith", "--profile", "admin"], 4, "no sharing profile"),
    (["isaac01", "--to", "nobody"], 4, "no user named"),
    (["review01", "--to", "asmith"], 8, "must be running"),
])
def test_grant_is_refused_locally(portal, args, code, message):
    fake = share_edh()
    result = run(fake, "share", "grant", *args, "--yes")
    assert result.exit_code == code, result.stderr
    assert message in result.stderr
    assert fake.sent("POST", GRANTS) == [] and portal.calls == []


def test_grant_needs_confirmation_and_warns_about_full_control(portal):
    fake = share_edh()
    result = run(fake, "share", "grant", "isaac01", "--to", "asmith")
    assert result.exit_code == 2 and portal.calls == [], "no confirmation: neither a prompt nor a sign-in"
    result = run(fake, "share", "grant", "isaac01", "--to", "asmith", "--profile", "full-control", "--yes")
    assert result.exit_code == 0 and "everything you can do" in result.stderr
    assert portal.changes() == [("POST", GRANTS)]


def test_grant_of_an_existing_share_is_a_conflict(portal):
    fake = share_edh()
    portal.refuse("POST", GRANTS, 409, "asmith already has an active share on this session -- revoke it first to "
                                      "change the permissions")
    result = run(fake, "share", "grant", "isaac01", "--to", "asmith", "--yes")
    assert result.exit_code == 8 and "Revoke the existing share" in result.stderr


def test_grant_when_sharing_is_off_for_the_desktop(portal):
    fake = share_edh()
    fake.on("GET", LIST, listing(u1={"sharing_enabled": False}))
    result = run(fake, "share", "grant", "isaac01", "--to", "asmith", "--yes")
    assert result.exit_code == 2 and "not available" in result.stderr and portal.calls == []


def test_share_expiry_rounds_up_to_the_next_quarter_hour():
    now = datetime(2026, 12, 17, 17, 2, 30, tzinfo=timezone.utc)
    assert cmd_share.share_expiry(3600, now) == "2026-12-17T18:15:00.000Z"
    assert cmd_share.share_expiry(900, datetime(2026, 12, 17, 17, 0, tzinfo=timezone.utc)) == "2026-12-17T17:15:00.000Z"


# ------------------------------------------------------------------------------------------- revoke, link

def test_revoke_only_acts_on_the_users_own_shares(portal):
    fake = share_edh()
    result = run(fake, "share", "revoke", G_OTHER, "--yes")
    assert result.exit_code == 4 and fake.sent("DELETE") == [] and portal.calls == []
    result = run(fake, "share", "revoke", "../tokens", "--yes")
    assert result.exit_code == 2 and fake.sent("DELETE") == [] and portal.calls == []


def test_revoke_a_share_of_the_users_desktop_and_a_received_share(portal):
    fake = share_edh()
    result = run(fake, "share", "revoke", G_MINE, "--yes", "--json")
    assert result.exit_code == 0 and doc(result)["data"]["role"] == "owner"
    result = run(fake, "share", "revoke", G_RECEIVED, "--yes", "--json")
    assert result.exit_code == 0 and doc(result)["data"]["role"] == "guest"
    assert portal.changes() == [("DELETE", f"{GRANTS}/{G_MINE}"), ("DELETE", f"{GRANTS}/{G_RECEIVED}")]
    assert fake.sent("DELETE") == [] and portal.closed == 2


def test_revoke_refused_by_edh_points_to_the_portal(portal):
    fake = share_edh()
    portal.refuse("DELETE", f"{GRANTS}/{G_MINE}", 403,
                  "Only the session owner, the guest, or an admin can revoke this share")
    result = run(fake, "share", "revoke", G_MINE, "--yes")
    assert result.exit_code == 3 and "portal" in result.stderr


def test_link_works_only_for_received_shares_and_opens_the_browser(portal):
    fake = share_edh()
    result = run(fake, "share", "link", G_MINE)
    assert result.exit_code == 4 and portal.calls == []
    result = run(fake, "share", "link", G_RECEIVED, "--json")
    assert result.exit_code == 0 and portal.opened and "FAKE-GUEST-LINK-TOKEN" in portal.opened[0]
    assert portal.changes() == [("POST", LINK)] and portal.bodies == [{"grant_id": G_RECEIVED}]
    assert doc(result)["data"]["host"] == "dcv.example.com" and "url" not in doc(result)["data"]
    assert fake.sent("POST", LINK) == []
    assert_no_secrets(result)


def test_link_show_url_prints_it_only_on_request(portal, monkeypatch):
    monkeypatch.setattr(cmd_share, "_open_browser", lambda url: pytest.fail("must not open a browser"))
    result = run(share_edh(), "share", "link", G_RECEIVED, "--show-url")
    assert result.exit_code == 0 and "FAKE-GUEST-LINK-TOKEN" in result.stdout
    assert "credential" in result.stderr


@pytest.mark.parametrize("command, message, hint", [
    (["link", G_RECEIVED], "Not authorized for this grant", "--portal"),
    (["link", G_RECEIVED], "Link sharing is not enabled for this cluster", "Link sharing is off"),
    (["grant", "isaac01", "--to", "asmith", "--yes"],
     "Cannot share to asmith: not in a shared project (scope=project requires overlapping project membership)",
     "one of your EDH projects"),
    (["grant", "isaac01", "--to", "asmith", "--yes"],
     "Session sharing is disabled cluster-wide (allowed_sharing_modes=[none])", "turned off for this EDH cluster"),
])
def test_each_edh_refusal_gets_its_own_hint(portal, command, message, hint):
    fake = share_edh()
    route = ("POST", LINK) if command[0] == "link" else ("POST", GRANTS)
    portal.refuse(*route, 403, message)
    result = run(fake, "share", *command)
    assert result.exit_code == 3 and hint in result.stderr


def test_sharing_settings_are_admin_only_and_not_used():
    refusal = answer("live_sharing_settings_401.json")
    assert refusal.status == 401 and refusal.exit_code == 3
    fake = share_edh()
    run(fake, "share", "list")
    assert all("settings" not in c["path"] for c in fake.calls)


def test_desktop_fixture_carries_the_broker_session_the_cli_shares_by():
    assert desktops()[U1]["broker_session_id"] == BROKER and desktops()[U2]["broker_session_id"] == ""
    assert cmd_desktop.project_desktop(desktops()[U1]).get("broker_session_id") is None
