"""Unit tests for the pai edh core library: TLS, client errors, credentials, output, settings, availability.

Offline: TLS runs against the loopback stub from conftest.py; AWS Secrets Manager, ACM and the OS keychain are
stubs. Both directions are covered: what must work works, and what must be refused is refused with nothing
sent.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from pai.edh import availability, config, credentials, output, tls
from pai.edh import client as C
from pai.edh.config import EdhConfigError, EdhSettings, load_settings
from pai.edh.credentials import TokenRecord, TokenStore, redact

TOKEN = "edh_" + ("TESTTOKEN" * 6)[:48]  # the conftest's fake token
RID = "5f0c2a9e-0000-4000-8000-00000000abcd"
UTC = timezone.utc
JSON = "application/json"
POSIX = os.name != "nt"
LIST = "/api/dcv/virtual_desktops/list"
LIVE = json.loads((Path(__file__).parent / "fixtures" / "i1" / "live_shapes.json").read_text())


def settings_for(edh_kit, endpoint="https://edh.example.com", **overrides):
    return edh_kit.make_settings(endpoint, **overrides)


@pytest.fixture
def state_env(tmp_path):
    return {"PAI_EDH_STATE_DIR": str(tmp_path / "state")}


# ======================================================================================== TLS

def test_pinned_tls_is_accepted_and_sends_the_expected_headers(edh_server, edh_client, edh_certs):
    edh_server.ok("GET", "/api/user/tokens", [])
    assert edh_client.request("GET", "/api/user/tokens") == []
    (seen,) = edh_server.requests
    assert seen.headers["x-edh-user"] == "jdoe"
    assert seen.headers["x-edh-token"] == TOKEN
    assert seen.headers["accept-language"] == "en"
    assert seen.headers["accept"] == JSON
    assert seen.headers["user-agent"].startswith("pai-cli/")
    assert edh_client.peer_sha256 == edh_certs.default_pin


def test_wrong_pin_is_refused_before_anything_is_sent(edh_server, edh_kit, edh_certs, edh_store):
    edh_server.ok("GET", "/api/user/tokens", [])
    settings = settings_for(edh_kit, edh_server.url, tls_pin_sha256=edh_certs.server_pin)  # another certificate
    client = C.EdhClient(settings, edh_store, auto_renew=False, sleep=lambda s: None)
    with pytest.raises(C.EdhTransportError) as info:
        client.request("GET", "/api/user/tokens")
    assert info.value.tls and info.value.exit_code == 7
    assert "does not match edh.tlsPinSha256" in info.value.message
    assert edh_server.requests == []  # no headers, no token, and no retry of a TLS refusal
    # The presented certificate's fingerprint is never part of the error (no trust on first use).
    assert edh_certs.default_pin not in info.value.message and edh_certs.default_pin not in str(info.value)


def test_check_peer_and_pin_helpers(edh_certs):
    pin = edh_certs.default_pin
    colons = ":".join(pin[i:i + 2] for i in range(0, 64, 2)).upper()
    assert tls.normalize_pin(colons) == pin
    with pytest.raises(EdhConfigError):
        tls.normalize_pin("abc123")
    der = ssl.PEM_cert_to_DER_cert(edh_certs.default_cert.read_text())
    sock = SimpleNamespace(getpeercert=lambda binary_form: der)
    assert tls.check_peer(sock, SimpleNamespace(tls_pin_sha256=pin)) == pin
    assert tls.check_peer(sock, None) == pin  # no pin configured: fingerprint only
    response = SimpleNamespace(fp=SimpleNamespace(raw=SimpleNamespace(_sock=sock)))
    assert tls.check_peer(response, pin) == pin
    with pytest.raises(tls.TlsPinError) as info:
        tls.check_peer(sock, "0" * 64)
    # The presented certificate's fingerprint is never part of the message (no trust on first use).
    assert pin not in str(info.value) and "nothing was sent" in str(info.value)
    assert "tls-pin --from-acm" in str(info.value)


def test_ca_bundle_verifies_the_chain(edh_ca_server, edh_kit, edh_certs, edh_store):
    edh_ca_server.ok("GET", "/api/user/tokens", [])
    good = settings_for(edh_kit, edh_ca_server.url, ca_bundle=str(edh_certs.ca_cert))
    assert C.EdhClient(good, edh_store, auto_renew=False).request("GET", "/api/user/tokens") == []
    unrelated = settings_for(edh_kit, edh_ca_server.url, ca_bundle=str(edh_certs.other_ca_cert))
    with pytest.raises(C.EdhTransportError) as info:
        C.EdhClient(unrelated, edh_store, auto_renew=False).request("GET", "/api/user/tokens")
    assert info.value.tls and "caBundle" in info.value.message
    assert len(edh_ca_server.requests) == 1
    with pytest.raises(EdhConfigError):
        tls.ssl_context(settings_for(edh_kit, ca_bundle="/nonexistent/ca.pem"))


def test_ca_bundle_alone_cannot_accept_edh_default_certificate_but_with_the_pin_it_can(
        edh_server, edh_kit, edh_certs, edh_store):
    edh_server.ok("GET", "/api/user/tokens", [])
    anchor_only = settings_for(edh_kit, edh_server.url, ca_bundle=str(edh_certs.default_cert))
    with pytest.raises(C.EdhTransportError) as info:  # chain is fine, but no subjectAltName matches the host
        C.EdhClient(anchor_only, edh_store, auto_renew=False).request("GET", "/api/user/tokens")
    assert info.value.tls and edh_server.requests == []
    both = settings_for(edh_kit, edh_server.url, ca_bundle=str(edh_certs.default_cert),
                        tls_pin_sha256=edh_certs.default_pin)
    assert C.EdhClient(both, edh_store, auto_renew=False).request("GET", "/api/user/tokens") == []


def test_verification_cannot_be_turned_off(edh_server, edh_store, monkeypatch):
    for name, value in {"PAI_EDH_INSECURE": "1", "PAI_EDH_INSECURE_TLS_FOR_TESTS": "1", "PAI_EDH_VERIFY": "false",
                        "PYTHONHTTPSVERIFY": "0", "SSL_CERT_FILE": "", "REQUESTS_CA_BUNDLE": ""}.items():
        monkeypatch.setenv(name, value)
    edh_server.ok("GET", "/api/user/tokens", [])
    settings = load_settings(config={"edh": {"clusterId": "edh-test1", "endpoint": edh_server.url, "user": "jdoe",
                                             "insecure": True, "verify": False, "tlsVerify": False}},
                             environ=dict(os.environ))
    with pytest.raises(C.EdhTransportError) as info:  # self-signed and no pin: refused
        C.EdhClient(settings, edh_store, auto_renew=False).request("GET", "/api/user/tokens")
    assert info.value.tls and "cannot be turned off" in info.value.message
    assert edh_server.requests == []
    names = {f.name for f in dataclasses.fields(EdhSettings)}
    assert not [n for n in names if re.search(r"insecure|verify|skip|unsafe", n)]


def test_every_context_verifies_the_server(edh_kit, edh_certs, edh_server):
    plain = tls.ssl_context(settings_for(edh_kit))
    bundle = tls.ssl_context(settings_for(edh_kit, ca_bundle=str(edh_certs.ca_cert)))
    pinned = tls.ssl_context(settings_for(edh_kit, tls_pin_sha256=edh_certs.default_pin))
    both = tls.ssl_context(settings_for(edh_kit, ca_bundle=str(edh_certs.ca_cert), tls_pin_sha256=edh_certs.default_pin))
    for ctx in (plain, bundle):
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    for ctx in (pinned, both):
        assert isinstance(ctx, tls._PinnedContext) and ctx._pai_pin == edh_certs.default_pin
    assert both.verify_mode == ssl.CERT_REQUIRED
    for ctx in (plain, bundle, pinned, both):
        assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2
    with pytest.raises(NotImplementedError):
        pinned.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO())
    bare = tls._PinnedContext(ssl.PROTOCOL_TLS_CLIENT)  # a pinned context without a pin fails closed
    bare.check_hostname = False
    bare.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", edh_server.port), timeout=5) as raw:
        with pytest.raises(EdhConfigError):
            bare.wrap_socket(raw, server_hostname="127.0.0.1")


def test_sources_contain_no_unverified_tls():
    package = Path(C.__file__).parent
    for path in package.glob("*.py"):
        text = path.read_text()
        assert "_create_unverified_context" not in text, path
        assert "verify=False" not in text, path
        if path.name != "tls.py":
            assert "CERT_NONE" not in text, path
    assert Path(tls.__file__).read_text().count("ssl.CERT_NONE") == 1  # only the pinned path


def test_pin_from_acm_with_stubbed_boto3(monkeypatch, edh_certs):
    pem = edh_certs.default_cert.read_text()
    sessions, calls = [], []

    class Acm:
        def get_certificate(self, CertificateArn):
            calls.append(CertificateArn)
            return {"Certificate": pem, "CertificateChain": ""}

    class Session:
        def client(self, name):
            assert name == "acm"
            return Acm()

    monkeypatch.setattr(tls, "_aws_session", lambda region, profile: sessions.append((region, profile)) or Session())
    arn = "arn:aws:acm:eu-west-1:111122223333:certificate/00000000-0000-0000-0000-000000000000"
    assert tls.pin_from_acm(arn) == edh_certs.default_pin
    assert tls.pin_from_acm(arn, "us-east-1", "example-profile") == edh_certs.default_pin
    assert sessions == [("eu-west-1", None), ("us-east-1", "example-profile")] and calls == [arn, arn]
    with pytest.raises(EdhConfigError):
        tls.pin_from_acm("arn:aws:iam::111122223333:role/example")


# ======================================================================================== client errors

@pytest.mark.parametrize("status,body,ctype,exc,exit_code", [
    (401, {"success": False, "message": "Not authorized"}, JSON, C.EdhAuthError, 3),
    (403, {"success": False, "message": "Token is not renewable"}, JSON, C.EdhAuthError, 3),
    (404, {"success": False, "message": "Session not found or not owned by user"}, JSON, C.EdhNotFound, 4),
    (404, "Not Found", "text/html; charset=utf-8", C.EdhNotFound, 5),
    (400, {"success": False, "message": f"session_uuid parameter is missing in the request.   (Request ID: {RID})"},
     JSON, C.EdhValidationError, 2),
    (400, {"success": False, "message": "Feature not available for you on this EDH cluster. Please contact your "
                                         "Administrator to enable it."}, JSON, C.EdhFeatureUnavailable, 3),
    (409, {"success": False, "message": "Token limit reached (5). Revoke an existing token first.",
           "existing_tokens": [{"name": "pai-cli-laptop1", "hint": "edh_TEST...000"}]}, JSON, C.EdhConflict, 3),
    (500, {"success": False, "message": f"Unable to retrieve SOCA Parameters (Request ID: {RID})"}, JSON,
     C.EdhServerError, 5),
    (500, {"message": "Internal Server Error"}, JSON, C.EdhServerError, 5),
    (502, "<html>Bad Gateway</html>", "text/html", C.EdhServerError, 5),
    (302, "", "text/html", C.EdhProtocolError, 5),
    (200, {"success": False, "message": "soft failure"}, JSON, C.EdhProtocolError, 5),
    (200, "<html>sign in</html>", "text/html", C.EdhProtocolError, 5),
])
def test_status_mapping(edh_server, edh_client, status, body, ctype, exc, exit_code):
    edh_server.route("PUT", "/api/dcv/virtual_desktops/stop", status, body, ctype)
    with pytest.raises(exc) as info:
        edh_client.request("PUT", "/api/dcv/virtual_desktops/stop", form={"session_uuid": "u1"})
    error = info.value
    assert type(error) is exc and error.status == status
    assert error.exit_code == exit_code == output.exit_code_for(error)
    if RID in json.dumps(body):
        assert error.request_id == RID and output.error_info(error)["edh_request_id"] == RID
    if status == 409:
        assert error.token_limit and error.body["existing_tokens"][0]["hint"] == "edh_TEST...000"
    if status == 401:
        assert "pai edh login" in error.message
    assert len(edh_server.requests) == 1  # writes are never retried


@pytest.mark.parametrize("message,exc,exit_code", [
    ("Unable to Launch Desktop isaac01 (owner: jdoe): Instance type g6e.48xlarge is not allowed by the software "
     "stack. Allowed instance types are: g6e.4xlarge", C.EdhValidationError, 5),
    ("Unable to Launch Desktop isaac01 (owner: jdoe): disk_size error: must be at least 512", C.EdhValidationError, 5),
    ("Unable to Launch Desktop isaac01 (owner: jdoe): You must specify a subnet_id and not use 'auto' when "
     "selecting a capacity reservation id.", C.EdhValidationError, 5),
    ("Project pai not found or deactivated", C.EdhValidationError, 5),
    ("Unable to Restart Desktop u1 (owner: jdoe): This virtual desktop seems to be already running.",
     C.EdhConflict, 8),
    ("Unable to Modify Desktop u1 (owner: jdoe): This Virtual Desktop is not stopped. You can only modify a "
     "stopped desktop.", C.EdhConflict, 8),
    ("Unable to Launch Desktop isaac01 (owner: jdoe): Max number of Linux or Windows session already reached for "
     "this user (Linux: Max 4, Windows: max 4)", C.EdhConflict, 8),
    ("Unable to update session schedule due to (sqlite3.OperationalError) database is locked", C.EdhServerError, 5),
    ("Unable to Restart Desktop u1 (owner: jdoe):  Unable to start instance due to An error occurred "
     "(UnauthorizedOperation) when calling the StartInstances operation", C.EdhServerError, 5),
])
def test_edh_validation_500s_are_told_apart_from_server_errors(edh_server, edh_client, message, exc, exit_code):
    edh_server.route("PUT", "/api/dcv/virtual_desktops/start", 500,
                     {"success": False, "message": f"{message} (Request ID: {RID})"})
    with pytest.raises(exc) as info:
        edh_client.request("PUT", "/api/dcv/virtual_desktops/start", form={"session_uuid": "u1"})
    assert type(info.value) is exc and info.value.exit_code == exit_code and info.value.request_id == RID


@pytest.mark.parametrize("message", [
    "Unable to Restart Desktop u1 (owner: jdoe):  Unable to start instance due to An error occurred "
    "(InsufficientInstanceCapacity) when calling the StartInstances operation: We currently do not have sufficient "
    "g6e.4xlarge capacity in the Availability Zone you requested (us-east-1a).",
    "Unable to Restart Desktop u1 (owner: jdoe):  Unable to start instance due to An error occurred "
    "(ReservationCapacityExceeded) when calling the StartInstances operation: The targeted Capacity Reservation "
    "does not have enough available instance capacity.",
    "Unable to Launch Desktop isaac01 (owner: jdoe): Unable to provision the Virtual Desktop because the available "
    "AWS capacity in the selected subnet is insufficient. Try again later or choose a different subnet / instance "
    "type.",
    "Unable to Launch Desktop isaac01 (owner: jdoe): Unable to validate capacity reservation due to Desired "
    "capacity 1 is greater than available capacity on cr-example: 0",
    "Unable to Launch Desktop isaac01 (owner: jdoe): Unable to find available capacity in all subnets provided "
    "['subnet-example']. Try again later.",
    "No reserved capacity available for g6e.4xlarge in subnet-example right now, and On-Demand fallback is "
    "disabled. Please try again later.",
])
def test_capacity_errors_are_detected(edh_server, edh_client, message):
    edh_server.route("PUT", "/api/dcv/virtual_desktops/start", 500, {"success": False, "message": message})
    with pytest.raises(C.EdhCapacityError) as info:
        edh_client.request("PUT", "/api/dcv/virtual_desktops/start", form={"session_uuid": "u1"})
    assert isinstance(info.value, C.EdhServerError) and info.value.exit_code == 5
    assert output.error_info(info.value)["kind"] == "capacity"
    assert C.is_capacity_error(message)


def test_non_capacity_messages_are_not_capacity_errors():
    for message in ("Unable to start instance due to An error occurred (UnauthorizedOperation)",
                    "This virtual desktop seems to be already running.", "Not authorized", "", None):
        assert not C.is_capacity_error(message)


@pytest.mark.parametrize("case", LIVE["cases"], ids=[c["name"] for c in LIVE["cases"]])
def test_recorded_edh_answers_are_classified(edh_client, case):
    response, expect = case["response"], case["expect"]
    body = response["body"]
    raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()

    def parse():
        return edh_client._parse(response["status"], {"Content-Type": response["content_type"]}, raw,
                                 case["request"]["method"], case["request"]["path"])

    if expect.get("ok"):
        assert parse() == body["message"]
        return
    with pytest.raises(C.EdhError) as info:
        parse()
    assert type(info.value).__name__ == expect["exception"]
    assert info.value.exit_code == expect["exit"]
    if "request_id" in expect:
        assert info.value.request_id == expect["request_id"]


def test_get_is_retried_on_503_and_writes_are_not(edh_server, edh_client, edh_kit):
    edh_server.route("GET", "/api/user/tokens", handler=[edh_kit.Reply(503, "busy", "text/plain"),
                                                         edh_kit.Reply(200, edh_kit.envelope([]))])
    assert edh_client.request("GET", "/api/user/tokens") == []
    assert len(edh_server.requests) == 2
    edh_server.route("POST", "/api/dcv/virtual_desktops/create", 503, "busy", "text/plain")
    with pytest.raises(C.EdhServerError):
        edh_client.request("POST", "/api/dcv/virtual_desktops/create", form={"session_name": "isaac01"})
    assert len(edh_server.requests) == 3


def test_form_encoding_including_delete_bodies(edh_server, edh_client):
    schedule = availability.schedule_for("workday")
    edh_server.ok("PUT", "/api/dcv/virtual_desktops/schedule", "Your virtual desktop schedule has been updated")
    reply = edh_client.request("PUT", "/api/dcv/virtual_desktops/schedule",
                               form={"session_uuid": "u1", "schedule": schedule, "hibernate": False, "skip": None})
    assert reply == "Your virtual desktop schedule has been updated"
    sent = edh_server.requests[-1]
    assert sent.headers["content-type"] == "application/x-www-form-urlencoded"
    assert json.loads(sent.form["schedule"]) == schedule and sent.form["hibernate"] == "false"
    assert "skip" not in sent.form
    edh_server.ok("DELETE", "/api/dcv/virtual_desktops/delete", "Desktop deleted")
    edh_client.request("DELETE", "/api/dcv/virtual_desktops/delete", form={"session_uuid": "u1"})
    assert edh_server.requests[-1].form == {"session_uuid": "u1"}
    edh_server.ok("POST", "/api/user/tokens/7/renew", {"id": 7})
    edh_client.request("POST", "/api/user/tokens/7/renew")
    assert edh_server.requests[-1].headers["content-length"] == "0"


def test_the_owner_always_comes_from_the_token(edh_server, edh_client):
    create = "/api/dcv/virtual_desktops/create"
    edh_server.ok("POST", create, "Session isaac01 started successfully.")
    assert edh_client.request("POST", create, form={"session_name": "isaac01"}) == "Session isaac01 started successfully."
    for kwargs in ({"form": {"session_name": "isaac01", "on_behalf_of": "asmith"}},
                   {"params": {"on_behalf_of": "asmith"}}, {"json": {"on_behalf_of": "asmith"}}):
        with pytest.raises(ValueError):
            edh_client.request("POST", create, **kwargs)
    with pytest.raises(ValueError):
        edh_client.request_text("GET", "/api/dcv/virtual_desktops/connection_file",
                                params={"session_uuid": "u1", "owner": "asmith"})
    assert len(edh_server.requests) == 1
    assert output.exit_code_for(ValueError("refused")) == 2


def test_paths_and_required_query_parameters(edh_server, edh_client):
    for bad in ("https://edh-other.example.com/api/user/tokens", "//edh-other.example.com/api", "/api/x?y=1",
                "api/user/tokens", "/api/x\r\nX-Injected: 1"):
        with pytest.raises(ValueError):
            edh_client.request("GET", bad)
    with pytest.raises(ValueError):
        edh_client.request("GET", LIST)
    with pytest.raises(ValueError):
        edh_client.request("GET", LIST, params={"is_active": "maybe"})
    assert edh_server.requests == []
    edh_server.ok("GET", LIST, {})
    assert edh_client.request("GET", LIST, params={"is_active": True}) == {}
    assert edh_server.requests[-1].query == {"is_active": "true"}


def test_request_text_for_connection_files(edh_server, edh_client):
    path = "/api/dcv/virtual_desktops/connection_file"
    edh_server.route("GET", path, 200, "[connect]\nhost=desktop.example\n", "text/plain")
    assert edh_client.request_text("GET", path, params={"session_uuid": "u1"}).startswith("[connect]")
    edh_server.route("GET", path, 404, {"success": False, "message": "Session not found or not owned by user"})
    with pytest.raises(C.EdhNotFound):
        edh_client.request_text("GET", path, params={"session_uuid": "u1"})


def test_endpoint_must_be_https_base_url(edh_kit, edh_store):
    for endpoint in ("http://edh.example.com", "https://edh.example.com/portal", "https://u:p@edh.example.com"):
        with pytest.raises(EdhConfigError):
            C.EdhClient(settings_for(edh_kit, endpoint), edh_store, auto_renew=False).request("GET", "/api/user/tokens")
    with pytest.raises(EdhConfigError):
        C.EdhClient(settings_for(edh_kit, None), edh_store, auto_renew=False).request("GET", "/api/user/tokens")


def test_password_login_sends_the_password_only_on_a_verified_connection(edh_server, edh_kit, edh_certs, state_env):
    path = C.AUTHENTICATE_PATH
    edh_server.ok("POST", path, {"id": 7, "token": edh_kit.OTHER_TOKEN, "name": "pai-cli-laptop1",
                                 "hint": "edh_OTHE...TKN", "expires_at": "2027-01-01T00:00:00Z", "renewable": True})
    settings = settings_for(edh_kit, edh_server.url, tls_pin_sha256=edh_certs.default_pin)
    client = C.EdhClient(settings, TokenStore(settings, environ=state_env), auto_renew=False)
    payload = {"name": "pai-cli-laptop1", "permissions": {"allow": {"/api/user/tokens": ["GET"]}},
               "lifetime_hours": 168, "renewable": True}
    message = client.password_login("jdoe", "Correct-Horse-Battery-9", payload)
    assert message["id"] == 7
    sent = edh_server.requests[-1]
    assert sent.headers["x-edh-password"] == "Correct-Horse-Battery-9" and "x-edh-token" not in sent.headers
    assert sent.json["lifetime_hours"] == 168
    assert "Correct-Horse-Battery-9" not in redact("typed Correct-Horse-Battery-9")
    assert edh_kit.OTHER_TOKEN not in redact(f"got {edh_kit.OTHER_TOKEN}")
    with pytest.raises(ValueError):
        client.password_login("jdoe", "Correct-Horse-Battery-9", {"name": "x", "permissions": {}})
    with pytest.raises(EdhConfigError):
        client.password_login("bad user", "Correct-Horse-Battery-9", payload)
    seen = len(edh_server.requests)
    wrong_pin = settings_for(edh_kit, edh_server.url, tls_pin_sha256=edh_certs.server_pin)
    with pytest.raises(C.EdhTransportError):
        C.EdhClient(wrong_pin, TokenStore(wrong_pin, environ=state_env)).password_login(
            "jdoe", "Correct-Horse-Battery-9", payload)
    assert len(edh_server.requests) == seen
    edh_server.route("POST", path, 401, {"success": False, "message": "Invalid credentials."})
    with pytest.raises(C.EdhAuthError) as info:
        client.password_login("jdoe", "Wrong-Horse-Battery-9", payload)
    assert info.value.exit_code == 3 and "Wrong-Horse-Battery-9" not in str(info.value)
    assert len(edh_server.requests) == seen + 1  # never retried


# ======================================================================================== redaction and output

def test_redaction_of_tokens_passwords_and_connection_secrets():
    token = "edh_" + ("Ab1!@#$%^&*-_=+" * 4)[:48]
    samples = [
        f"X-Edh-Token: {token}", f"x-edh-password: p&ss w0rd", f'{{"token": "{token}", "token_id": 4}}',
        f"{{'X-Edh-Token': 'a&b'}}", f"see {token} here", "https://desk.example/?authToken=secret-value-9&x=1",
        "connection_string=https://desk.example/x", "Authorization: Basic Zm9vOmJhcg==",
        f"token={token}&next=1", 'password: "pass word 1"',
    ]
    for text in samples:
        cleaned = redact(text)
        for secret in (token[4:20], "p&ss", "a&b", "secret-value-9", "Zm9vOmJhcg", "pass word 1", "desk.example/x"):
            assert secret not in cleaned, (text, cleaned)
        assert redact(cleaned) == cleaned  # idempotent
    for keep in ("password must be at least 8 characters", "Token revoked", "token_id=4", "hint edh_AbCd...xyz"):
        assert redact(keep) == keep
    assert credentials.redact_obj({"token": {"id": 4, "hint": "edh_TEST...000"}, "password": 12345678,
                                   "session_token": "abc", "renewable": True}) == {
        "token": {"id": 4, "hint": "edh_TEST...000"}, "password": "[REDACTED]", "session_token": "[REDACTED]",
        "renewable": True}


def test_redaction_keeps_sentences_that_only_mention_a_token_or_password():
    from pai.edh import cmd_stack

    for keep in ("No usable EDH token: not logged in to EDH", "EDH refused the token: it is invalid",
                 cmd_stack.ADMIN_HINT, "the password: it must be changed in the portal first"):
        assert redact(keep) == keep, keep
    # Values still go: after "=", after ":" without a space, and alone (or before punctuation) after ": ".
    for text, secret in (("password: hunter2", "hunter2"), ("password:hunter2 rest", "hunter2"),
                         ("token: abc123\nnext: x", "abc123"), ("password: hunter2 (expired)", "hunter2"),
                         ("token=abc123 more", "abc123"), ("passwd: s3cr3t.", "s3cr3t")):
        cleaned = redact(text)
        assert secret not in cleaned and redact(cleaned) == cleaned, (text, cleaned)


def test_tokens_never_reach_errors_reprs_or_output(edh_server, edh_client, capsys):
    edh_server.route("PUT", "/api/dcv/virtual_desktops/start", 500,
                     {"success": False, "message": f"header was X-Edh-Token: {TOKEN}"})
    with pytest.raises(C.EdhError) as info:
        edh_client.request("PUT", "/api/dcv/virtual_desktops/start", form={"session_uuid": "u1"})
    assert TOKEN not in str(info.value) and TOKEN not in json.dumps(output.error_info(info.value))
    record = TokenRecord("jdoe", TOKEN, 7, "2027-01-01T00:00:00Z")
    assert TOKEN not in repr(record) and TOKEN not in str(record) and record.hint == TOKEN[:8] + "..." + TOKEN[-3:]
    data = {"record": record, "token": TOKEN, "note": f"X-Edh-Token: {TOKEN}",
            "desktop": {"connection_string": "https://desk.example/?authToken=secret-value-9"}}
    for fmt in ("json", "text"):
        output.emit(data, fmt, command="whoami", warnings=[f"leaked {TOKEN}?"])
        captured = capsys.readouterr()
        assert TOKEN not in captured.out + captured.err and "secret-value-9" not in captured.out + captured.err
    output.emit_error(info.value, "text")
    assert TOKEN not in capsys.readouterr().err


def test_json_output_is_one_envelope(capsys):
    output.emit({"desktop": {"name": "isaac01", "state": "running"}}, "json", command="desktop.show", warnings=["w1"])
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"schema": "pai.edh/v1", "command": "desktop.show", "ok": True,
                                        "data": {"desktop": {"name": "isaac01", "state": "running"}},
                                        "warnings": ["w1"], "error": None}
    assert captured.err == ""
    output.emit({"n": 1}, "jsonl", command="batch.logs")
    line = capsys.readouterr().out
    assert line.count("\n") == 1 and json.loads(line)["data"] == {"n": 1}


def test_emit_error_envelope_and_text(capsys):
    error = C.EdhCapacityError(500, "Unable to start instance due to An error occurred (InsufficientInstanceCapacity)"
                                    f" (Request ID: {RID})")
    assert output.emit_error(error, "json", command="desktop.start", stage="start", data={"desktop": "isaac01"}) == 5
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is False and doc["data"] == {"desktop": "isaac01"}
    assert doc["error"] == {"code": "edh-error", "exit": 5, "kind": "capacity", "message": error.message,
                            "stage": "start", "edh_status": 500, "edh_request_id": RID}
    assert output.emit_error(C.EdhNotFound(404, "Session not found or not owned by user"), "text") == 4
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("error: Session not found")


@pytest.mark.parametrize("error,code", [
    (C.EdhAuthError(401, "x"), 3), (C.EdhNotLoggedIn(None, "x"), 3), (C.EdhFeatureUnavailable(400, "x"), 3),
    (C.EdhNotFound(404, "x"), 4), (C.EdhNotFound(404, "x", unknown_path=True), 5),
    (C.EdhValidationError(400, "x"), 2), (C.EdhValidationError(500, "x"), 5),
    (C.EdhConflict(500, "already running"), 8), (C.EdhConflict(409, "limit", body={"existing_tokens": []}), 3),
    (C.EdhServerError(503, "x"), 5), (C.EdhCapacityError(500, "x"), 5), (C.EdhProtocolError(302, "x"), 5),
    (C.EdhTimeoutError(None, "x"), 6), (C.EdhTransportError(None, "x"), 7), (EdhConfigError("x"), 2),
    (KeyboardInterrupt(), 1), (RuntimeError("x"), 5),
])
def test_exit_codes(error, code):
    assert output.exit_code_for(error) == code
    assert output.error_info(error)["code"] == output.EXIT_NAMES[code]


def test_text_rendering_projection_and_format_selection(capsys):
    rows = [{"session_name": "isaac01", "session_uuid": "u1", "state": "running",
             "connection_string": "https://desk.example/?authToken=secret-value-9"},
            {"session_name": "isaac02", "session_uuid": "u2", "state": "stopped"}]
    rename = {"session_name": "name", "session_uuid": "uuid"}
    projected = [output.project(row, output.DESKTOP_FIELDS, rename) for row in rows]
    assert projected[0] == {"name": "isaac01", "uuid": "u1", "state": "running"}
    output.emit(projected, "text")
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["NAME", "UUID", "STATE"] and lines[2].split() == ["isaac02", "u2", "stopped"]
    output.emit({"user": "jdoe", "renewable": True}, "text")
    assert capsys.readouterr().out.splitlines() == ["user       jdoe", "renewable  yes"]
    assert output.resolve_format(False, {"PAI_EDH_OUTPUT": "json"}) == "json"
    assert output.resolve_format(True, {}) == "json" and output.resolve_format(False, {}) == "text"
    assert output.money(3.00424) == {"amount": 3.00424, "currency": "USD", "basis": "on-demand"}


# ======================================================================================== settings

def test_load_settings_precedence_and_coercion():
    cfg = {"aws": {"region": "us-east-2"}, "edh": {
        "_comment": "ignored", "clusterId": "edh-test1", "endpoint": "https://edh.example.com/", "user": "jdoe",
        "workdayWindow": "09:00-18:30", "fallbackInstanceTypes": "g6e.8xlarge, g7.8xlarge", "softwareStackId": "12",
        "availabilityDefault": "on_demand", "tlsPinSha256": ":".join(["AB"] * 32), "awsProfile": "",
        "reserved": {"capacityReservationId": "cr-example", "subnetId": "subnet-example", "instanceType": "g6e.4xlarge",
                     "endsAt": "2027-06-30T00:00:00Z"},
        "batch": {"defaultQueue": "pai-queue"},
        "clusters": {"edh-test2": {"endpoint": "https://edh-two.example.com", "user": "asmith"}}}}
    s = load_settings(config=cfg, environ={})
    assert (s.cluster_id, s.endpoint, s.user, s.region) == ("edh-test1", "https://edh.example.com", "jdoe", "us-east-2")
    assert s.workday_window == (540, 1110) and s.fallback_instance_types == ("g6e.8xlarge", "g7.8xlarge")
    assert s.software_stack_id == 12 and s.availability_default == "on-demand" and s.aws_profile is None
    assert s.reserved == {"capacity_reservation_id": "cr-example", "subnet_id": "subnet-example",
                          "instance_type": "g6e.4xlarge", "ends_at": "2027-06-30T00:00:00Z"}
    assert s.batch == {"default_queue": "pai-queue"} and s.tls_pin_sha256 == "ab" * 32
    assert s.secret_id == "physical-ai/edh/edh-test1/jdoe" and s.host == "edh.example.com"
    env = {"PAI_EDH_ENDPOINT": "https://edh-env.example.com", "PAI_EDH_USER": "asmith", "PAI_EDH_CLUSTER": "edh-test2",
           "AWS_DEFAULT_REGION": "eu-central-1"}
    s2 = load_settings(config=cfg, environ=env)
    assert (s2.cluster_id, s2.endpoint, s2.user, s2.region) == (
        "edh-test2", "https://edh-env.example.com", "asmith", "eu-central-1")
    s3 = load_settings("edh-test2", config=cfg, environ={})
    assert (s3.endpoint, s3.user) == ("https://edh-two.example.com", "asmith")
    assert load_settings("edh-test1", config=cfg, environ={"PAI_EDH_CLUSTER": "edh-test2"}).cluster_id == "edh-test1"
    empty = load_settings(config={"edh": {"clusterId": "", "endpoint": "", "user": "", "reserved": {}}}, environ={})
    assert (empty.cluster_id, empty.endpoint, empty.user, empty.reserved) == (None, None, None, None)
    assert empty.availability_default == "workday" and empty.workday_window == (480, 1140)
    # Environment-agnostic: no built-in Region. Without edh.region, AWS_DEFAULT_REGION or aws.region the
    # Region stays unset (boto3 then uses the AWS profile's Region) instead of a guessed default.
    assert empty.region is None and empty.schedule_timezone == "UTC"
    assert load_settings(config={"aws": {"region": "eu-west-1"}}, environ={}).region == "eu-west-1"
    assert load_settings(config={"edh": {"region": "ap-south-1"}, "aws": {"region": "eu-west-1"}},
                         environ={"AWS_DEFAULT_REGION": "sa-east-1"}).region == "ap-south-1"
    assert isinstance(load_settings(environ={}), EdhSettings)  # the repository's own config.json loads


def test_secrets_manager_layer_without_a_region_is_skipped_not_guessed(tmp_path, monkeypatch):
    """No Region anywhere: the Secrets Manager layer warns and the next layer is used; nothing crashes."""

    class NoRegionError(Exception):  # the botocore exception name the store recognizes
        pass

    class RegionlessSession:
        def get_credentials(self):
            return SimpleNamespace(method="sso")

        def client(self, name):
            raise NoRegionError("You must specify a region.")

    monkeypatch.setattr(credentials, "_aws_session", lambda profile, region: RegionlessSession())
    settings = EdhSettings(cluster_id="edh-test1", endpoint="https://edh.example.com", user="jdoe")
    assert settings.region is None
    store = TokenStore(settings, layers=("secretsmanager", "file"), environ={}, state_dir_path=tmp_path / "state")
    assert store.find() is None and store.source == "none"
    assert any("no AWS Region is set" in w and "edh.region" in w for w in store.warnings)
    saved = store.save(TokenRecord(user="jdoe", token="edh_" + "x" * 40, token_id=7))
    assert saved == "file"


@pytest.mark.parametrize("edh,env", [
    ({"endpoint": "http://edh.example.com"}, {}), ({"endpoint": "https://edh.example.com/portal"}, {}),
    ({"endpoint": "https://u:p@edh.example.com"}, {}), ({"clusterId": "edh_bad/../x"}, {}),
    ({"user": "bad user"}, {}), ({"workdayWindow": "19:00-08:00"}, {}), ({"workdayWindow": "8 to 7"}, {}),
    ({"availabilityDefault": "sometimes"}, {}), ({"tlsPinSha256": "1234"}, {}), ({}, {"PAI_EDH_ENDPOINT": "http://x"}),
    ({"reserved": "{not json"}, {}),
])
def test_load_settings_refuses_bad_values(edh, env):
    with pytest.raises(EdhConfigError):
        load_settings(config={"edh": edh}, environ=env)


# ======================================================================================== credentials

class FakeSecrets:
    """Stub of the boto3 Secrets Manager client."""

    def __init__(self, secrets=None, fail=None):
        self.secrets, self.fail, self.calls, self.created = dict(secrets or {}), dict(fail or {}), [], []

    @staticmethod
    def _error(code, operation):
        return ClientError({"Error": {"Code": code, "Message": code}}, operation)

    def get_secret_value(self, SecretId):
        self.calls.append(("get", SecretId))
        if "get" in self.fail:
            raise self._error(self.fail["get"], "GetSecretValue")
        if SecretId not in self.secrets:
            raise self._error("ResourceNotFoundException", "GetSecretValue")
        return {"Name": SecretId, "SecretString": self.secrets[SecretId]}

    def put_secret_value(self, SecretId, SecretString):
        self.calls.append(("put", SecretId))
        if "put" in self.fail:
            raise self._error(self.fail["put"], "PutSecretValue")
        if SecretId not in self.secrets:
            raise self._error("ResourceNotFoundException", "PutSecretValue")
        self.secrets[SecretId] = SecretString
        return {}

    def create_secret(self, Name, SecretString, Description=None, Tags=None, **extra):
        self.calls.append(("create", Name))
        if "create" in self.fail:
            raise self._error(self.fail["create"], "CreateSecret")
        self.secrets[Name] = SecretString
        self.created.append((Name, Tags))
        self.create_extra = dict(extra)
        return {}


class FakeSession:
    def __init__(self, client, method="sso"):
        self._client, self.method = client, method

    def get_credentials(self):
        return SimpleNamespace(method=self.method)

    def client(self, name):
        assert name == "secretsmanager"
        return self._client


class FakeKeychain:
    """Stands in for `security` (macOS) and `secret-tool` (Linux) behind subprocess.run."""

    def __init__(self, real_run):
        self.items, self.argvs, self.stdins, self.fail_writes, self._real = {}, [], [], False, real_run

    def __call__(self, cmd, *args, input=None, **kwargs):
        if cmd[0] not in ("security", "secret-tool"):
            return self._real(cmd, *args, input=input, **kwargs)
        self.argvs.append(list(cmd))
        self.stdins.append(input)

        def done(code, out=""):
            return subprocess.CompletedProcess(cmd, code, out, "")

        if cmd[0] == "security":
            if cmd[1] == "-i":
                words = input.split()
                assert words[0] == "add-generic-password"
                if self.fail_writes:
                    return done(1)
                self.items[(words[words.index("-s") + 1], words[words.index("-a") + 1])] = words[words.index("-w") + 1]
                return done(0)
            key = (cmd[cmd.index("-s") + 1], cmd[cmd.index("-a") + 1])
            if cmd[1] == "find-generic-password":
                return done(0, self.items[key] + "\n") if key in self.items else done(44)
            if cmd[1] == "delete-generic-password":
                return done(0) if self.items.pop(key, None) else done(44)
        else:
            key = (cmd[cmd.index("service") + 1], cmd[cmd.index("account") + 1])
            if cmd[1] == "store":
                if self.fail_writes:
                    return done(1)
                self.items[key] = input
                return done(0)
            if cmd[1] == "lookup":
                return done(0, self.items[key]) if key in self.items else done(1)
            if cmd[1] == "clear":
                self.items.pop(key, None)
                return done(0)
        raise AssertionError(cmd)


@pytest.fixture
def secrets(monkeypatch):
    fake = FakeSecrets()
    monkeypatch.setattr(credentials, "_aws_session", lambda profile, region: FakeSession(fake))
    return fake


@pytest.fixture
def keychain(monkeypatch):
    fake = FakeKeychain(subprocess.run)
    monkeypatch.setattr(credentials, "_platform", lambda: "darwin")
    monkeypatch.setattr(credentials.shutil, "which",
                        lambda name: f"/usr/bin/{name}" if name in ("security", "secret-tool") else None)
    monkeypatch.setattr(credentials.subprocess, "run", fake)
    return fake


def future(hours):
    return datetime.now(UTC) + timedelta(hours=hours)


def test_layered_resolution_order(secrets, keychain, edh_kit, state_env):
    settings = settings_for(edh_kit)
    tokens = {layer: f"edh_{layer[0].upper() * 48}" for layer in ("env", "secretsmanager", "keychain", "file")}
    for layer in ("secretsmanager", "keychain", "file"):  # the file last: the state file is shared metadata
        assert TokenStore(settings, environ=state_env).save(TokenRecord("jdoe", tokens[layer], 7, future(100)),
                                                            target=layer) == layer
    env = {**state_env, "PAI_EDH_TOKEN": tokens["env"], "PAI_EDH_USER": "jdoe"}
    expected = [("env", env), ("secretsmanager", state_env)]
    for layer, environ in expected:
        store = TokenStore(settings, environ=environ)
        assert (store.get().token, store.source) == (tokens[layer], layer)
    secrets.secrets.clear()
    store = TokenStore(settings, environ=state_env)
    assert (store.get().token, store.source) == (tokens["keychain"], "keychain")
    keychain.items.clear()
    store = TokenStore(settings, environ=state_env)
    assert (store.get().token, store.source) == (tokens["file"], "file")
    store.state_path().unlink()
    with pytest.raises(C.EdhNotLoggedIn) as info:
        TokenStore(settings, environ=state_env).get()
    assert info.value.exit_code == 3 and "pai edh login" in info.value.message
    with pytest.raises(EdhConfigError):  # an environment token needs its user
        TokenStore(settings_for(edh_kit, user=None), environ={**state_env, "PAI_EDH_TOKEN": tokens["env"]}).get()


def test_secrets_manager_read_and_write(secrets, edh_kit, state_env):
    settings = settings_for(edh_kit, tls_pin_sha256="ab" * 32)
    store = TokenStore(settings, environ=state_env)
    record = TokenRecord("jdoe", TOKEN, 7, "2027-01-01T00:00:00Z", name="pai-cli-laptop1", renewable=True)
    assert store.save(record) == "secretsmanager" and store.source == "secretsmanager"
    name, tags = secrets.created[0]
    assert name == "physical-ai/edh/edh-test1/jdoe"
    assert {"Key": "pai:protected", "Value": "true"} in tags and {"Key": "Project", "Value": "physical-ai"} in tags
    data = json.loads(secrets.secrets[name])
    assert {k: data[k] for k in ("cluster_id", "endpoint", "user", "token", "token_id", "expires_at",
                                 "tls_cert_sha256", "token_name", "renewable")} == {
        "cluster_id": "edh-test1", "endpoint": "https://edh.example.com", "user": "jdoe", "token": TOKEN,
        "token_id": 7, "expires_at": "2027-01-01T00:00:00Z", "tls_cert_sha256": "ab" * 32,
        "token_name": "pai-cli-laptop1", "renewable": True}
    state = json.loads(store.state_path().read_text())
    assert state["token"] is None and state["token_store"] == "secretsmanager" and state["user"] == "jdoe"
    assert state["secret_id"] == name
    fresh = TokenStore(settings_for(edh_kit, None, user=None), environ=state_env)  # a new shell, cluster id only
    found = fresh.get()
    assert (found.token, found.user, fresh.source) == (TOKEN, "jdoe", "secretsmanager")
    assert found.endpoint == "https://edh.example.com" and found.tls_pin_sha256 == "ab" * 32
    secrets.secrets[name] = json.dumps({**data, "tls_cert_acm_arn": "arn:aws:acm:eu-west-1:111122223333:certificate/x"})
    again = TokenStore(settings, environ=state_env)
    renewed = again.get()
    renewed.expires_at = future(24)
    assert again.save(renewed) == "secretsmanager"
    assert json.loads(secrets.secrets[name])["tls_cert_acm_arn"].endswith("certificate/x")  # operator fields survive
    assert "secretsmanager" in TokenStore(settings, environ=state_env).delete()
    assert json.loads(secrets.secrets[name])["token"] is None  # logged out: tombstone, secret kept
    with pytest.raises(C.EdhNotLoggedIn):
        TokenStore(settings, environ=state_env).get()


def test_a_new_token_secret_uses_the_configured_kms_key_or_the_aws_managed_key(secrets, edh_kit, state_env):
    record = TokenRecord("jdoe", TOKEN, 7, "2027-01-01T00:00:00Z", name="pai-cli-laptop1", renewable=True)
    assert TokenStore(settings_for(edh_kit), environ=state_env).save(record) == "secretsmanager"
    assert "KmsKeyId" not in secrets.create_extra  # the AWS managed key
    secrets.secrets.clear()
    key = "arn:aws:kms:eu-west-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"
    assert TokenStore(settings_for(edh_kit, token_secret_kms_key_id=key), environ=state_env).save(record) == \
        "secretsmanager"
    assert secrets.create_extra == {"KmsKeyId": key}
    loaded = load_settings(config={"edh": {"clusterId": "edh-test1", "tokenSecretKmsKeyId": "alias/pai-edh-tokens"}},
                           environ={}, remembered=False)
    assert loaded.token_secret_kms_key_id == "alias/pai-edh-tokens"
    with pytest.raises(EdhConfigError, match="tokenSecretKmsKeyId"):
        load_settings(config={"edh": {"tokenSecretKmsKeyId": "my key"}}, environ={}, remembered=False)


def test_secrets_manager_skips_machine_roles_and_falls_back_on_errors(monkeypatch, edh_kit, state_env):
    secret_id = "physical-ai/edh/edh-test1/jdoe"
    fake = FakeSecrets({secret_id: json.dumps({"cluster_id": "edh-test1", "user": "jdoe", "token": TOKEN})})
    monkeypatch.setattr(credentials, "_aws_session", lambda p, r: FakeSession(fake, method="iam-role"))
    store = TokenStore(settings_for(edh_kit), environ=state_env)
    assert store.find() is None and fake.calls == []
    assert any("machine role" in warning for warning in store.warnings)
    explicit = TokenStore(settings_for(edh_kit, token_secret_id=secret_id), environ=state_env)
    assert explicit.get().token == TOKEN and explicit.source == "secretsmanager"
    denied = FakeSecrets(fail={"get": "AccessDeniedException", "put": "AccessDeniedException"})
    monkeypatch.setattr(credentials, "_aws_session", lambda p, r: FakeSession(denied))
    store = TokenStore(settings_for(edh_kit), environ=state_env)
    assert store.find() is None and any("AccessDeniedException" in w for w in store.warnings)
    assert store.save(TokenRecord("jdoe", TOKEN, 7, future(100))) == "file"  # falls back, with a warning
    assert any("could not store the token in secretsmanager" in w for w in store.warnings)


@pytest.mark.parametrize("stored", [
    {"cluster_id": "edh-test2", "user": "jdoe", "token": TOKEN},
    {"cluster_id": "edh-test1", "user": "asmith", "token": TOKEN},
    {"cluster_id": "edh-test1", "user": "jdoe", "token": TOKEN, "endpoint": "https://edh-other.example.com"},
])
def test_a_stored_token_is_bound_to_its_cluster_user_and_endpoint(secrets, edh_kit, state_env, stored):
    secrets.secrets["physical-ai/edh/edh-test1/jdoe"] = json.dumps(stored)
    with pytest.raises(EdhConfigError):
        TokenStore(settings_for(edh_kit), environ=state_env).get()


@pytest.mark.parametrize("platform,tool", [("darwin", "security"), ("linux", "secret-tool")])
def test_keychain_through_stubbed_subprocess(monkeypatch, keychain, edh_kit, state_env, platform, tool):
    monkeypatch.setattr(credentials, "_platform", lambda: platform)
    settings = settings_for(edh_kit)
    store = TokenStore(settings, environ=state_env)
    assert store.save(TokenRecord("jdoe", TOKEN, 7, "2027-01-01T00:00:00Z")) == "keychain"
    assert {argv[0] for argv in keychain.argvs} == {tool}
    assert all(TOKEN not in " ".join(argv) for argv in keychain.argvs)  # never in a process argument list
    assert all(TOKEN not in (stdin or "") for stdin in keychain.stdins)  # stdin carries an encoded payload
    state = json.loads(store.state_path().read_text())
    assert state["token"] is None and state["token_store"] == "keychain"
    fresh = TokenStore(settings_for(edh_kit, user=None), environ=state_env)
    assert (fresh.get().token, fresh.source) == (TOKEN, "keychain")
    assert "keychain" in TokenStore(settings, environ=state_env).delete() and keychain.items == {}


def test_keychain_failure_falls_back_to_the_file(keychain, edh_kit, state_env):
    keychain.fail_writes = True
    store = TokenStore(settings_for(edh_kit), environ=state_env)
    assert store.save(TokenRecord("jdoe", TOKEN, 7, future(100))) == "file"
    assert any("keychain" in warning for warning in store.warnings)


@pytest.mark.skipif(not POSIX, reason="POSIX file modes")
def test_state_file_is_owner_only_and_wider_modes_are_refused(edh_kit, state_env):
    store = TokenStore(settings_for(edh_kit), environ=state_env)
    assert store.save(TokenRecord("jdoe", TOKEN, 7, "2027-01-01T00:00:00Z")) == "file"
    path = store.state_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["edh-test1.json"]  # atomic write, no temp file left
    assert json.loads(path.read_text())["token"] == TOKEN
    os.chmod(path, 0o644)
    with pytest.raises(C.EdhAuthError) as info:
        TokenStore(settings_for(edh_kit), environ=state_env).get()
    assert "chmod 600" in info.value.message and info.value.exit_code == 3
    os.chmod(path, 0o600)
    os.chmod(path.parent, 0o755)
    with pytest.raises(C.EdhAuthError, match="chmod 700"):
        TokenStore(settings_for(edh_kit), environ=state_env).get()
    os.chmod(path.parent, 0o700)
    assert TokenStore(settings_for(edh_kit, None, cluster_id=None, user=None), environ=state_env).get().token == TOKEN
    (path.parent / "edh-test2.json").write_text("{}")
    os.chmod(path.parent / "edh-test2.json", 0o600)
    with pytest.raises(EdhConfigError):  # two clusters and none named
        TokenStore(settings_for(edh_kit, None, cluster_id=None, user=None), environ=state_env).get()


def test_default_state_directory(monkeypatch, tmp_path):
    assert credentials.state_dir({"PAI_EDH_STATE_DIR": str(tmp_path / "s")}) == tmp_path / "s"
    assert credentials.state_dir({"XDG_CONFIG_HOME": str(tmp_path / "x")}) == tmp_path / "x" / "pai" / "edh"
    assert credentials.state_dir({}) == Path.home() / ".config" / "pai" / "edh"


# ======================================================================================== renewal

def edh_style(dt):
    return dt.isoformat() + "Z"  # EDH appends Z to an offset-aware time: "...+00:00Z"


def renew_reply(hours):
    return {"success": True, "message": {"id": 7, "name": "pai-cli-laptop1", "expires_at": edh_style(future(hours)),
                                         "renewal_count": 1, "max_renewals": 1000}}


def file_store(settings, state_env, hours, **fields):
    store = TokenStore(settings, environ=state_env)
    store.save(TokenRecord("jdoe", TOKEN, fields.pop("token_id", 7), future(hours) if hours is not None else None,
                           **fields), target="file")
    return TokenStore(settings, environ=state_env)


def test_client_renews_before_expiry_once(edh_server, edh_settings, state_env):
    file_store(edh_settings, state_env, 10, renewable=True)
    edh_server.route("POST", "/api/user/tokens/7/renew", 200, renew_reply(24))
    edh_server.ok("GET", "/api/user/tokens", [])
    store = TokenStore(edh_settings, environ=state_env)
    client = C.EdhClient(edh_settings, store, sleep=lambda s: None)
    client.request("GET", "/api/user/tokens")
    client.request("GET", "/api/user/tokens")
    assert [(r.method, r.path) for r in edh_server.requests] == [
        ("POST", "/api/user/tokens/7/renew"), ("GET", "/api/user/tokens"), ("GET", "/api/user/tokens")]
    saved = json.loads(store.state_path().read_text())
    assert saved["renewal_hours"] == 24 and saved["token"] == TOKEN
    assert credentials.parse_time(saved["expires_at"]) > future(23)


def test_renewal_never_shortens_a_token_and_honours_the_72h_window(edh_server, edh_settings, state_env):
    edh_server.route("POST", "/api/user/tokens/7/renew", 200, renew_reply(168))
    store = file_store(edh_settings, state_env, 50)  # EDH renews to now + 24 h by default: 50 h is better kept
    client = C.EdhClient(edh_settings, store, auto_renew=False)
    assert store.renew_if_needed(client) is False and edh_server.requests == []
    store = file_store(edh_settings, state_env, 60, renewal_hours=168)  # learned: renewal gives 168 h
    client = C.EdhClient(edh_settings, store, auto_renew=False)
    assert store.renew_if_needed(client) is True
    assert credentials.parse_time(json.loads(store.state_path().read_text())["expires_at"]) > future(167)
    store = file_store(edh_settings, state_env, 80, renewal_hours=168)  # more than 72 h left: nothing to do
    assert store.renew_if_needed(C.EdhClient(edh_settings, store, auto_renew=False)) is False
    assert len(edh_server.requests) == 1


def test_renewal_edge_cases(edh_server, edh_settings, state_env):
    env_store = TokenStore(edh_settings, layers=("env",), environ={"PAI_EDH_TOKEN": TOKEN, "PAI_EDH_USER": "jdoe"})
    assert env_store.renew_if_needed(C.EdhClient(edh_settings, env_store, auto_renew=False)) is False
    edh_server.route("POST", "/api/user/tokens/7/renew", 403, {"success": False, "message": "Maximum renewals reached"})
    store = file_store(edh_settings, state_env, 5)
    assert store.renew_if_needed(C.EdhClient(edh_settings, store, auto_renew=False)) is False
    assert any("refused to renew" in warning for warning in store.warnings)
    assert json.loads(store.state_path().read_text())["renewable"] is False
    seen = len(edh_server.requests)
    again = TokenStore(edh_settings, environ=state_env)
    assert again.renew_if_needed(C.EdhClient(edh_settings, again, auto_renew=False)) is False
    assert len(edh_server.requests) == seen  # not asked again
    edh_server.route("POST", "/api/user/tokens/7/renew", 401, {"success": False, "message": "Not authorized"})
    store = file_store(edh_settings, state_env, 5, renewable=True)
    with pytest.raises(C.EdhAuthError):
        store.renew_if_needed(C.EdhClient(edh_settings, store, auto_renew=False))


def test_renewal_threshold_is_72h_or_three_quarters_of_the_renewal_length():
    hours = lambda h: credentials.renew_threshold(h).total_seconds() / 3600  # noqa: E731
    assert hours(24) == 18 and hours(None) == 18 and hours("bad") == 18  # EDH's default policy
    assert hours(168) == 72 and hours(720) == 72 and hours(8) == 6 and hours(1) == 0.75


class BudgetedEdh:
    """EDH's renewal rule in memory: now + the renewal length, at most ``max_renewals`` times, then 403."""

    def __init__(self, clock, max_renewals=10, renewal_hours=24):
        self.clock, self.max_renewals, self.renewal_hours, self.count, self.calls = clock, max_renewals, \
            renewal_hours, 0, []

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, self.clock[0]))
        if self.count >= self.max_renewals:
            raise C.EdhAuthError(403, "Maximum renewals reached")
        self.count += 1
        return {"id": 7, "expires_at": edh_style(self.clock[0] + timedelta(hours=self.renewal_hours)),
                "renewal_count": self.count, "max_renewals": self.max_renewals}


def test_hourly_use_spends_the_renewal_budget_slowly_and_never_shortens_the_token(edh_kit, state_env):
    """max_renewals 10 and a command every hour: every renewal gains at least a quarter of the 24 h renewal
    length, so the ten renewals add days, not hours (one renewal per command spent them in about 9 hours)."""
    start = datetime(2027, 1, 4, 8, 0, tzinfo=UTC)
    first_expiry = start + timedelta(hours=17)  # just below the 18 h threshold
    settings = settings_for(edh_kit)
    TokenStore(settings, environ=state_env).save(
        TokenRecord("jdoe", TOKEN, 7, first_expiry, renewable=True, renewal_hours=24), target="file")
    clock = [start]
    edh = BudgetedEdh(clock)
    store = TokenStore(settings, environ=state_env)
    expiries = [first_expiry]
    while clock[0] < store.get().expires_at:
        if store.renew_if_needed(edh, now=clock[0]):
            expiries.append(store.get().expires_at)
        clock[0] += timedelta(hours=1)
    gains = [(b - a).total_seconds() / 3600 for a, b in zip(expiries, expiries[1:])]
    assert edh.count == 10 and len(edh.calls) == 10, "the CLI stops asking once EDH's budget is used"
    assert all(gain >= 6 for gain in gains), gains  # never shorter, and at least a quarter of 24 h each time
    assert (expiries[-1] - first_expiry) >= timedelta(hours=60)
    assert any("for the last time" in w and "pai edh login" in w for w in store.warnings)
    saved = json.loads(store.state_path().read_text())
    assert saved["renewable"] is False and credentials.parse_time(saved["expires_at"]) == expiries[-1]


def test_the_last_command_of_a_workday_carries_the_token_to_the_next_morning(edh_kit, state_env):
    """EDH's default 24 h renewal: commands from 09:00 to 18:00 keep the token valid at 09:00 the next day."""
    start = datetime(2027, 1, 4, 9, 0, tzinfo=UTC)
    settings = settings_for(edh_kit)
    TokenStore(settings, environ=state_env).save(
        TokenRecord("jdoe", TOKEN, 7, start + timedelta(hours=20), renewable=True), target="file")
    clock = [start]
    edh = BudgetedEdh(clock, max_renewals=1000)
    store = TokenStore(settings, environ=state_env)
    for day in range(5):
        for hour in range(9, 19):
            clock[0] = start.replace(hour=hour) + timedelta(days=day)
            assert store.get().expires_at > clock[0], f"expired on day {day} at {hour}:00"
            store.renew_if_needed(edh, now=clock[0])
    assert 5 <= edh.count <= 10, edh.count  # one or two renewals per workday, not one per command


def test_an_unreadable_secrets_manager_is_quiet_when_the_token_lives_in_another_layer(monkeypatch, edh_kit,
                                                                                       state_env):
    denied = FakeSecrets(fail={"get": "AccessDeniedException", "put": "AccessDeniedException",
                               "create": "AccessDeniedException"})
    monkeypatch.setattr(credentials, "_aws_session", lambda p, r: FakeSession(denied))
    settings = settings_for(edh_kit)
    login = TokenStore(settings, environ=state_env)
    assert login.save(TokenRecord("jdoe", TOKEN, 7, future(100))) == "file"  # the login says why: SM refused it
    assert any("could not store the token in secretsmanager" in w for w in login.warnings)
    for _ in range(2):  # every later command
        store = TokenStore(settings, environ=state_env)
        assert (store.get().token, store.source) == (TOKEN, "file")
        assert store.warnings == [], store.warnings
    assert [c for c in denied.calls if c[0] == "get"], "the lookup order stays env, Secrets Manager, keychain, file"
    monkeypatch.setattr(credentials, "_aws_session", lambda p, r: FakeSession(denied, method="iam-role"))
    machine = TokenStore(settings, environ=state_env)
    assert machine.get().token == TOKEN and machine.warnings == []  # an EDH desktop's role: quiet as well
    store.state_path().unlink()  # nothing recorded: the problem is reported again
    monkeypatch.setattr(credentials, "_aws_session", lambda p, r: FakeSession(denied))
    fresh = TokenStore(settings, environ=state_env)
    assert fresh.find() is None and any("AccessDeniedException" in w for w in fresh.warnings)


def test_remember_records_a_token_kept_elsewhere_without_storing_it_again(secrets, edh_kit, state_env):
    settings = settings_for(edh_kit, tls_pin_sha256="cd" * 32)
    store = TokenStore(settings, environ=state_env)
    path = store.remember(TokenRecord("jdoe", TOKEN, 7, future(100)), "secretsmanager")
    state = json.loads(path.read_text())
    assert (state["token"], state["token_store"], state["user"]) == (None, "secretsmanager", "jdoe")
    assert state["tls_cert_sha256"] == "cd" * 32 and state["secret_id"] == "physical-ai/edh/edh-test1/jdoe"
    assert secrets.calls == [], "the token is not written again"
    assert TOKEN not in path.read_text()
    with pytest.raises(ValueError):
        store.remember(TokenRecord("jdoe", TOKEN), "env")


@pytest.mark.skipif(not POSIX, reason="POSIX file modes")
def test_load_settings_falls_back_to_what_the_last_login_remembered(edh_kit, state_env):
    settings = settings_for(edh_kit, tls_pin_sha256="ab" * 32)
    TokenStore(settings, environ=state_env).save(TokenRecord("jdoe", TOKEN, 7, future(100)), target="file")
    empty = {"edh": {"clusterId": "", "endpoint": "", "user": ""}}
    s = load_settings(config=empty, environ=state_env)
    assert (s.cluster_id, s.endpoint, s.user, s.tls_pin_sha256) == (
        "edh-test1", "https://edh.example.com", "jdoe", "ab" * 32)
    # Flags, variables and config.json win; a remembered pin belongs to the remembered portal only.
    moved = load_settings(config={"edh": {"endpoint": "https://edh-new.example.com"}}, environ=state_env)
    assert moved.endpoint == "https://edh-new.example.com" and moved.tls_pin_sha256 is None
    assert load_settings(config=empty, environ={**state_env, "PAI_EDH_CA_BUNDLE": "/ca.pem"}).tls_pin_sha256 is None
    assert load_settings(config=empty, environ={**state_env, "PAI_EDH_USER": "asmith"}).user == "asmith"
    assert load_settings(config=empty, environ=state_env, remembered=False).cluster_id is None
    path = Path(state_env["PAI_EDH_STATE_DIR"]) / "edh-test1.json"
    os.chmod(path, 0o644)  # others could change it: it counts as nothing remembered
    assert load_settings(config=empty, environ=state_env).endpoint is None
    os.chmod(path, 0o600)
    second = path.parent / "edh-test2.json"
    second.write_text(json.dumps({"cluster_id": "edh-test2", "endpoint": "https://edh-two.example.com"}))
    os.chmod(second, 0o600)
    assert load_settings(config=empty, environ=state_env).cluster_id is None  # several clusters: none guessed
    assert load_settings("edh-test2", config=empty, environ=state_env).endpoint == "https://edh-two.example.com"


def test_renewal_learns_the_token_id_from_its_hint(edh_server, edh_settings, state_env):
    store = file_store(edh_settings, state_env, None, token_id=None)
    hint = TOKEN[:8] + "..." + TOKEN[-3:]
    edh_server.ok("GET", "/api/user/tokens", [{"id": 3, "hint": "edh_OTHE...TKN", "expires_at": edh_style(future(5))},
                                              {"id": 9, "hint": hint, "name": "pai-cli-laptop1", "renewable": True,
                                               "expires_at": edh_style(future(5))}])
    edh_server.route("POST", "/api/user/tokens/9/renew", 200, renew_reply(24))
    assert store.renew_if_needed(C.EdhClient(edh_settings, store, auto_renew=False)) is True
    assert [(r.method, r.path) for r in edh_server.requests] == [("GET", "/api/user/tokens"),
                                                                 ("POST", "/api/user/tokens/9/renew")]
    assert json.loads(store.state_path().read_text())["token_id"] == 9


def test_time_parsing():
    assert credentials.parse_time("2026-12-18T10:15:00.123456+00:00Z") == datetime(2026, 12, 18, 10, 15, 0, 123456,
                                                                                    tzinfo=UTC)
    assert credentials.parse_time("2027-01-19T10:15:00Z") == datetime(2027, 1, 19, 10, 15, tzinfo=UTC)
    assert credentials.parse_time("2027-01-19T11:15:00+01:00") == datetime(2027, 1, 19, 10, 15, tzinfo=UTC)
    assert credentials.parse_time("2027-01-19T10:15:00") == datetime(2027, 1, 19, 10, 15, tzinfo=UTC)
    assert credentials.parse_time(None) is None
    with pytest.raises(ValueError):
        credentials.parse_time("soon")
    assert credentials.format_time(datetime(2027, 1, 19, 10, 15, 30, 999, tzinfo=UTC)) == "2027-01-19T10:15:30Z"


# ======================================================================================== availability

def test_schedules_for_each_option():
    workday = availability.schedule_for("workday")
    assert list(workday) == list(availability.DAYS)
    assert all(workday[d] == {"start": 480, "stop": 1140} for d in availability.WORKDAYS)
    assert workday["saturday"] == workday["sunday"] == {"start": 0, "stop": 0}
    assert availability.schedule_for("workday", (540, 1080))["friday"] == {"start": 540, "stop": 1080}
    assert availability.schedule_for("office", "07:30-17:00")["monday"] == {"start": 450, "stop": 1020}
    for option in ("on-demand", "reserved", "ondemand"):
        assert all(day == {"start": 0, "stop": 0} for day in availability.schedule_for(option).values())
    assert all(day == {"start": 0, "stop": 1440} for day in availability.schedule_for("always").values())
    for option in availability.PRESETS:
        for day in availability.schedule_for(option).values():
            assert 0 <= day["start"] <= day["stop"] <= 1440 and (day["start"], day["stop"]) != (1440, 1440)
    for window in ("19:00-08:00", "08:00-08:00", (0, 1441), "25:00-26:00", "08:61-09:00"):
        with pytest.raises(EdhConfigError):
            availability.schedule_for("workday", window)
    with pytest.raises(EdhConfigError):
        availability.schedule_for("sometimes")


def test_schedule_classification():
    assert availability.classify_schedule(json.dumps(availability.schedule_for("workday"))) == "workday"
    assert availability.window_of(availability.schedule_for("workday", "09:00-17:00")) == (540, 1020)
    assert availability.classify_schedule(availability.schedule_for("on-demand")) == "on-demand"
    assert availability.classify_schedule(availability.schedule_for("always")) == "always"
    mixed = availability.schedule_for("workday")
    mixed["friday"] = {"start": 480, "stop": 900}
    assert availability.classify_schedule(mixed) == "custom" and availability.window_of(mixed) is None
    assert availability.classify_schedule("not json") == "custom"
    assert availability.format_window((480, 1140)) == "08:00-19:00"


def test_local_window_conversion_to_cluster_time():
    pytest.importorskip("zoneinfo")
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo("America/New_York")
    except Exception:
        pytest.skip("no time zone database")
    day = date(2027, 1, 13)
    assert availability.local_window_to_cluster("08:00-19:00", "America/New_York", "UTC", day) == (780, 1440)
    assert availability.local_window_to_cluster("08:00-19:00", "Europe/Berlin", "UTC", day) == (420, 1080)
    with pytest.raises(EdhConfigError):
        availability.local_window_to_cluster("08:00-19:00", "Asia/Tokyo", "UTC", day)  # starts the day before
    with pytest.raises(EdhConfigError):
        availability.local_window_to_cluster("08:00-19:00", "Not/AZone", "UTC", day)


def test_next_fallback_type(edh_kit):
    s = settings_for(edh_kit, None, instance_type="g6e.4xlarge",
                     fallback_instance_types=("g6e.8xlarge", "g7.8xlarge", "g6e.metal-example"))
    allowed = ["g6e.4xlarge", "g6e.8xlarge", "g7.8xlarge", "g6e.metal-example"]
    assert availability.next_fallback_type("g6e.4xlarge", s, allowed) == "g6e.8xlarge"
    assert availability.next_fallback_type("g6e.8xlarge", s, allowed) == "g7.8xlarge"
    assert availability.next_fallback_type("g7.8xlarge", s, allowed) is None  # metal sizes are never offered
    assert availability.next_fallback_type("g6e.4xlarge", s, ["g6e.4xlarge", "g7.8xlarge"]) == "g7.8xlarge"
    assert availability.next_fallback_type("g6e.4xlarge", s, {"x86_64": ["g6e.8xlarge"]}) == "g6e.8xlarge"
    assert availability.next_fallback_type("g6e.2xlarge", s, allowed) == "g6e.8xlarge"
    assert availability.next_fallback_type("g6e.4xlarge", s, None) == "g6e.8xlarge"
    assert availability.next_fallback_type("g6e.4xlarge", s, allowed, reserved=True) is None
    assert availability.next_fallback_type("g6e.4xlarge", settings_for(edh_kit, None), allowed) is None


def test_reservation_end_warning(edh_kit):
    s = settings_for(edh_kit, None, reserved={"capacity_reservation_id": "cr-example", "ends_at": "2027-03-15T12:00:00Z"})
    warning = availability.reservation_warning(s, datetime(2027, 3, 11, tzinfo=UTC))
    assert "cr-example" in warning and "2027-03-15T12:00:00Z" in warning and "in 4 days" in warning
    assert availability.reservation_warning(s, datetime(2026, 12, 1, tzinfo=UTC)) is None
    assert "ended" in availability.reservation_warning(s, datetime(2027, 4, 1, tzinfo=UTC))
    assert availability.reservation_warning(settings_for(edh_kit, None), datetime(2027, 1, 5, tzinfo=UTC)) is None
    assert "ISO 8601" in availability.reservation_warning({"ends_at": "soon"})


# ======================================================================================== packaging

def test_core_modules_do_not_import_boto3_at_import_time():
    code = ("import sys, pai.edh.client, pai.edh.output, pai.edh.availability, pai.edh.tls, pai.edh.credentials; "
            "print('boto3' in sys.modules)")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60)
    assert result.stdout.strip() == "False"


# ----------------------------------------------------------------------------------------------- the system layer

def _system_file(tmp_path, monkeypatch, edh, mode=0o644, folder_mode=0o755):
    folder = tmp_path / "etc-pai"
    folder.mkdir()
    path = folder / "config.json"
    path.write_text(json.dumps({"_comment": "test", "edh": edh}))
    os.chmod(path, mode)
    os.chmod(folder, folder_mode)
    from pai.edh import config as edh_config

    monkeypatch.setattr(edh_config, "SYSTEM_CONFIG_PATH", str(path))
    monkeypatch.setattr(edh_config, "SYSTEM_OWNER_UID", os.getuid())  # tests cannot make root-owned files
    return path


@pytest.mark.skipif(os.name != "posix", reason="POSIX only")
def test_the_system_layer_is_read_only_from_a_file_nobody_else_can_change(tmp_path, monkeypatch):
    from pai.edh import config as edh_config

    edh = {"clusterId": "edh-example", "endpoint": "https://edh.example.com", "tlsPinSha256": "ab" * 32,
           "region": "eu-west-1", "user": "jdoe"}
    path = _system_file(tmp_path, monkeypatch, edh)
    found = edh_config.system_settings()
    assert found == {"cluster_id": "edh-example", "endpoint": "https://edh.example.com",
                     "tls_pin_sha256": "AB" * 32 if found.get("tls_pin_sha256", "").isupper() else "ab" * 32,
                     "region": "eu-west-1"}, "only the five keys count (never a user name)"
    os.chmod(path, 0o664)
    assert edh_config.system_settings() == {}, "group-writable"
    os.chmod(path, 0o644)
    os.chmod(path.parent, 0o777)
    assert edh_config.system_settings() == {}, "a folder others can write"
    os.chmod(path.parent, 0o755)
    link = path.parent / "link.json"
    link.symlink_to(path)
    monkeypatch.setattr(edh_config, "SYSTEM_CONFIG_PATH", str(link))
    assert edh_config.system_settings() == {}, "never through a symbolic link"
    monkeypatch.setattr(edh_config, "SYSTEM_OWNER_UID", os.getuid() + 1)
    monkeypatch.setattr(edh_config, "SYSTEM_CONFIG_PATH", str(path))
    assert edh_config.system_settings() == {}, "owned by someone else"


@pytest.mark.skipif(os.name != "posix", reason="POSIX only")
@pytest.mark.parametrize("edh", [{"clusterId": "edh-example", "endpoint": "http://edh.example.com"},
                                 {"clusterId": "edh-example", "caBundle": "relative/ca.pem"},
                                 {"clusterId": "not a cluster"}, {"endpoint": "https://edh.example.com"}])
def test_an_invalid_system_layer_is_ignored_as_a_whole(tmp_path, monkeypatch, edh):
    from pai.edh import config as edh_config

    _system_file(tmp_path, monkeypatch, edh)
    assert edh_config.system_settings() == {}


def test_the_system_layer_fills_only_unset_values_of_its_own_cluster():
    from pai.edh import config as edh_config

    system = {"cluster_id": "edh-example", "endpoint": "https://edh.example.com", "ca_bundle": "/etc/pai/edh-ca.pem",
              "region": "eu-west-1"}
    empty = EdhSettings(cluster_id=None, endpoint=None, user=None)
    filled = edh_config.apply_system_layer(empty, system)
    assert (filled.cluster_id, filled.endpoint, filled.ca_bundle, filled.region) == (
        "edh-example", "https://edh.example.com", "/etc/pai/edh-ca.pem", "eu-west-1")
    other = EdhSettings(cluster_id="edh-other", endpoint=None, user=None)
    assert edh_config.apply_system_layer(other, system) is other, "never for another cluster"
    elsewhere = EdhSettings(cluster_id="edh-example", endpoint="https://other.example.com", user=None)
    kept = edh_config.apply_system_layer(elsewhere, system)
    assert kept.endpoint == "https://other.example.com" and kept.ca_bundle is None, "trust only for its own portal"


@pytest.mark.skipif(os.name != "posix", reason="POSIX only")
def test_load_settings_uses_the_system_layer_last(tmp_path, monkeypatch):
    from pai.edh import config as edh_config

    _system_file(tmp_path, monkeypatch, {"clusterId": "edh-example", "endpoint": "https://edh.example.com",
                                         "region": "eu-west-1"})
    monkeypatch.setattr(edh_config, "_read_config", lambda: {"edh": {}})
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    settings = edh_config.load_settings()
    assert settings.cluster_id == "edh-example" and settings.endpoint == "https://edh.example.com"
    monkeypatch.setenv("PAI_EDH_ENDPOINT", "https://portal.example.com")
    assert edh_config.load_settings().endpoint == "https://portal.example.com", "the environment wins"
    assert edh_config.load_settings(config={"edh": {}}).cluster_id is None, "a given configuration replaces the files"


def test_the_new_edh_keys_parse_and_refuse_bad_values():
    from pai.edh import config as edh_config

    s = edh_config.load_settings(config={"edh": {"desktopInstallDiskGb": "300", "desktopSoftwareParameter":
                                                 "/team-ai/edh/desktop-software", "imageBakeProject": "pai-image-bake",
                                                 "runs": {"recordsBucket": "b"}, "eks": {}, "catalog": {"lock": "x"}}},
                                 environ={})
    assert (s.desktop_install_disk_gb, s.desktop_software_parameter, s.image_bake_project) == (
        300, "/team-ai/edh/desktop-software", "pai-image-bake")
    assert s.runs == {"records_bucket": "b"} and s.eks is None and s.catalog == {"lock": "x"}
    for block in ({"desktopInstallDiskGb": "0"}, {"desktopInstallDiskGb": "big"},
                  {"desktopSoftwareParameter": "no-slash"}, {"imageBakeProject": "bad project"}):
        with pytest.raises(edh_config.EdhConfigError):
            edh_config.load_settings(config={"edh": block}, environ={})
    assert {"batch", "runs", "eks", "catalog"} <= set(edh_config.TEAM_KEYS)


def test_catalog_errors_keep_their_exit_code_and_hint_in_the_envelope():
    from pai.edh import output
    from pai.edh.catalog.errors import LockError, NotReady

    assert output.exit_code_for(NotReady("not ready", hint="ask the PAI administrator")) == 4
    info = output.error_info(LockError("no lock", hint="pai edh catalog compile"))
    assert info["exit"] == 2 and info["kind"] == "lock" and info["hint"] == "pai edh catalog compile"
    assert output.EXIT_NAMES[10] == "run-failed" and output.EXIT_NAMES[130] == "interrupted"
