"""A fake EDH 26.11.0 portal and REST API, served over HTTPS on 127.0.0.1, for the identity tests.

It implements what `pai edh login`, `whoami`, `logout`, `token ...`, `admin user ...`, `desktop list` and
`share ...` call, with EDH's behaviour: the password exchange for a scoped token at
``POST /api/user/tokens/authenticate`` (user and password in the ``X-EDH-USER`` and ``X-EDH-PASSWORD`` headers,
the token request as JSON), the form login at ``POST /auth`` with JSON answers, server-side sessions
whose API access starts on the first portal page (``GET /``), ``GET /ping`` clearing the session, scoped tokens
(exact paths, a trailing ``*`` as a prefix, deny before allow), the five-token limit with ``existing_tokens``,
renewal to now + 24 h, administrator-only directory writes, HTTP 500 with ``(Request ID: ...)`` for directory
errors and HTTP 403 for writes on an existing directory, and session sharing whose changes (create, revoke,
link) take the user from the portal session, so token callers are refused with 403 as in EDH 26.11.0. Every
request is recorded for the assertions.

The server certificate is self-signed for EDH's placeholder name (no subjectAltName), like EDH's default
certificate, so the tests use the certificate pin. Fakes for AWS Secrets Manager and the macOS keychain are
here as well.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import re
import secrets
import ssl
import string
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from pai.edh.client import HEADER_PASSWORD, HEADER_TOKEN, HEADER_USER

TOKEN_CHARS = string.ascii_letters + string.digits + "!@#$%^&*-_=+"
PLACEHOLDER_CN = "EDH.DEFAULT.CREATE.YOUR.OWN.CERTIFICATE"
EXTERNAL_DIRECTORY = ("This EDH cluster is connected to an existing directory that it does not manage. Users and "
                      "groups must be administered in that directory. Detected provider: existing_active_directory")
USER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,31}$")


def make_certificate(directory: Path) -> tuple:
    """Self-signed certificate like EDH's default one: ``(cert_path, key_path, sha256 of the DER)``."""
    cert, key = Path(directory) / "edh-test.crt", Path(directory) / "edh-test.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-days", "2", "-subj", f"/CN={PLACEHOLDER_CN}", "-keyout", str(key),
                    "-out", str(cert)], check=True, capture_output=True)
    return cert, key, hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()


def iso(moment: datetime) -> str:
    """EDH's time format: naive UTC isoformat with microseconds and a trailing Z."""
    return moment.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def scope_allows(permissions: dict, method: str, path: str) -> bool:
    def match(rules):
        for pattern, methods in (rules or {}).items():
            ok = path.startswith(pattern[:-1]) if pattern.endswith("*") else path == pattern
            if ok and ("*" in methods or method in methods):
                return True
        return False

    return not match(permissions.get("deny")) and match(permissions.get("allow"))


@dataclass
class Request:
    method: str
    path: str
    query: dict
    headers: dict  # lower-case names
    body: bytes

    def header(self, name: str):
        return self.headers.get(name.lower())

    def form(self) -> dict:
        return {k: v[0] for k, v in parse_qs(self.body.decode("utf-8"), keep_blank_values=True).items()}

    def json(self):
        return json.loads(self.body.decode("utf-8") or "null")

    def arg(self, name: str):
        values = self.query.get(name)
        return values[0] if values else None

    def cookie(self, name: str):
        for part in (self.header("Cookie") or "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return value
        return None

    def edh_headers(self) -> list:
        return [k for k in self.headers if k.startswith("x-edh-")]


@dataclass
class Reply:
    status: int
    payload: object = None  # dict -> JSON; str -> text/html
    headers: list = field(default_factory=list)


def _json(status: int, message, success: bool = True, **extra) -> Reply:
    return Reply(status, {"success": success, "message": message, **extra})


def _error(helper: str, status: int = 500) -> Reply:
    return _json(status, f" {helper} (Request ID: {uuid.uuid4()})", success=False)


NOT_AUTHORIZED = _json(401, "Not authorized", success=False)


class FakeEdh:
    def __init__(self, cert: Path, key: Path):
        self.users: dict = {}
        self.groups: dict = {"pai-users": set(), "pai-viewers": set()}
        self.tokens: dict = {}
        self.sessions: dict = {}
        self.issued_sessions: list = []
        self.requests: list = []
        self.external_directory = False
        self.soft_create_errors = False
        self.max_tokens = 5
        self.renewal_hours = 24
        self.desktops: dict = {}
        self.grants: dict = {}
        self.link_mode = True
        self.profiles = [{"pk": "00000000-0000-4000-8000-000000000a01", "profile_name": "View Only",
                          "permissions": ["display", "pointer", "audio-out"], "is_default": True, "enabled": True},
                         {"pk": "00000000-0000-4000-8000-000000000a02", "profile_name": "Collaborate",
                          "permissions": ["display", "pointer", "keyboard", "mouse"], "is_default": False,
                          "enabled": True}]
        self._next_id = 1
        self._lock = threading.Lock()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # -- lifecycle and test helpers -------------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> "FakeEdh":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def add_user(self, name, password, sudo=False, email=None, groups=("pai-users",)):
        self.users[name] = {"password": password, "sudo": sudo, "email": email or f"{name}@example.com",
                            "first_name": None, "last_name": None, "shell": "/bin/bash"}
        for group in groups:
            self.groups.setdefault(group, set()).add(name)

    def issue_token(self, user, permissions, lifetime_hours=720, renewable=True, name="pai-cli-seeded",
                    created_at=None) -> tuple:
        """Create a token directly (as the portal page My API Tokens would). Returns ``(id, token)``."""
        token = "edh_" + "".join(secrets.choice(TOKEN_CHARS) for _ in range(48))
        created = created_at or _now()
        record = {"id": self._next_id, "user": user, "name": name, "token": token,
                  "hint": f"{token[:8]}...{token[-3:]}", "permissions": permissions,
                  "expires_at": created + timedelta(hours=lifetime_hours), "renewable": renewable,
                  "renewal_count": 0, "max_renewals": 1000, "created_at": created, "created_by": user,
                  "last_used_at": None, "revoked": False}
        self.tokens[self._next_id] = record
        self._next_id += 1
        return record["id"], token

    def active_tokens(self, user=None) -> list:
        now = _now()
        return [t for t in self.tokens.values() if not t["revoked"] and t["expires_at"] > now
                and (user is None or t["user"] == user)]

    def add_desktop(self, owner, name, state="running") -> dict:
        """A desktop of ``owner``; a running one has a DCV broker session, which sharing needs."""
        uuid_ = str(uuid.uuid4())
        self.desktops[uuid_] = {"session_uuid": uuid_, "session_name": name, "session_owner": owner,
                                "session_state": state, "os_family": "linux", "instance_type": "g6e.4xlarge",
                                "broker_session_id": str(uuid.uuid4()) if state == "running" else "",
                                "sharing_enabled": True, "active_grants_count": 0,
                                "session_local_admin_password": "FAKE-LOCAL-ADMIN-PASSWORD"}
        return self.desktops[uuid_]

    def calls(self, method=None, path=None) -> list:
        return [r for r in self.requests if (method is None or r.method == method)
                and (path is None or r.path == path)]

    # -- dispatch -------------------------------------------------------------------------------------

    def dispatch(self, handler, method: str) -> None:
        parts = urlsplit(handler.path)
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        request = Request(method, parts.path, parse_qs(parts.query), {k.lower(): v for k, v in
                                                                         handler.headers.items()}, body)
        with self._lock:
            self.requests.append(request)
            try:
                reply = self.route(request)
            except Exception as exc:  # a fake bug must show up as an answer, not as a hang
                reply = _error(f"fake EDH failure: {exc!r}")
        if isinstance(reply.payload, dict):
            raw, ctype = json.dumps(reply.payload).encode("utf-8"), "application/json"
        else:
            raw, ctype = str(reply.payload or "").encode("utf-8"), "text/html; charset=utf-8"
        handler.send_response(reply.status)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("Connection", "close")
        for name, value in reply.headers:
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(raw)

    def route(self, r: Request) -> Reply:
        if r.path == "/auth":
            return self._auth(r) if r.method == "POST" else Reply(405, "Method Not Allowed")
        if r.path == "/" and r.method == "GET":
            return self._home(r)
        if r.path == "/ping" and r.method == "GET":
            return self._ping(r)
        if r.path == "/logout" and r.method != "POST":
            return Reply(405, "Method Not Allowed")
        if r.path == "/api/user/tokens/authenticate":
            return self._authenticate(r) if r.method == "POST" else \
                _json(405, "The method is not allowed for the requested URL.", success=False)
        if r.path.startswith("/api/"):
            return self._api(r)
        return Reply(404, "<!doctype html><title>404 Not Found</title>")

    def _authenticate(self, r: Request) -> Reply:
        """EDH 26.11.0's password exchange: no session and no token, the token request as JSON."""
        user, password = r.header(HEADER_USER), r.header(HEADER_PASSWORD)
        if not user or not password:
            return _json(401, "X-EDH-USER and X-EDH-PASSWORD headers are required.", success=False)
        account = self.users.get(user.lower())
        if account is None or account["password"] != password:
            return _json(401, "Invalid credentials.", success=False)
        return self._create_token(r, user.lower())

    # -- portal views ---------------------------------------------------------------------------------

    def _session(self, r: Request):
        sid = r.cookie("session")
        return self.sessions.get(sid) if sid else None

    def _auth(self, r: Request) -> Reply:
        form = r.form()
        wants_json = "application/json" in (r.header("Accept") or "") or \
            r.header("X-Requested-With") == "XMLHttpRequest"
        user, password = form.get("user"), form.get("password")
        if user is None or password is None:
            return _json(400, "user and password are required", success=False) if wants_json else \
                Reply(302, "", [("Location", "/login")])
        account = self.users.get(user.lower())
        if account is None or account["password"] != password:
            return _json(401, "Invalid credentials.", success=False) if wants_json else \
                Reply(302, "", [("Location", "/login")])
        sid = secrets.token_urlsafe(24)
        self.sessions[sid] = {"user": user.lower(), "sudoers": account["sudo"], "api_key": None}
        self.issued_sessions.append(sid)
        cookie = ("Set-Cookie", f"session={sid}; Expires=Fri, 01 Jan 2100 00:00:00 GMT; HttpOnly; Path=/")
        if not wants_json:
            return Reply(302, "", [("Location", "/"), cookie])
        return Reply(200, {"success": True, "user": user.lower(), "sudoers": account["sudo"], "redirect": "/"},
                     [cookie])

    def _home(self, r: Request) -> Reply:
        session = self._session(r)
        if session is None:
            return Reply(302, "", [("Location", "/login")])
        session["api_key"] = session["api_key"] or "session-" + secrets.token_hex(16)
        return Reply(200, "<!doctype html><title>EDH</title>")

    def _ping(self, r: Request) -> Reply:
        sid = r.cookie("session")
        if sid:
            self.sessions.pop(sid, None)
        return Reply(200, "Alive", [("Set-Cookie", "session=; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; "
                                                   "Path=/")])

    # -- API ------------------------------------------------------------------------------------------

    def _token_record(self, user, token):
        now = _now()
        for record in self.tokens.values():
            if record["token"] == token and record["user"] == user and not record["revoked"] \
                    and record["expires_at"] > now:
                return record
        return None

    def _session_user(self, r: Request) -> str:
        """The portal session's user, as EDH's sharing handlers read it; empty for token callers."""
        if r.header(HEADER_USER) and r.header(HEADER_TOKEN):
            return ""
        session = self._session(r)
        return session["user"] if session and session.get("api_key") else ""

    def _caller(self, r: Request, admin: bool = False):
        user, token = r.header(HEADER_USER), r.header(HEADER_TOKEN)
        if user and token:
            record = self._token_record(user, token)
            if record is None or not scope_allows(record["permissions"], r.method, r.path):
                return None
            if admin and not self.users.get(user, {}).get("sudo"):
                return None
            record["last_used_at"] = _now()
            return user
        session = self._session(r)
        if session and session.get("api_key"):
            if user and user != session["user"]:
                return None
            if admin and not (session["sudoers"] and self.users.get(session["user"], {}).get("sudo")):
                return None
            return session["user"]
        return None

    @staticmethod
    def entry(record: dict, admin_view: bool = False) -> dict:
        item = {"id": record["id"], "name": record["name"], "hint": record["hint"],
                "permissions": record["permissions"], "expires_at": iso(record["expires_at"]),
                "renewable": record["renewable"], "renewal_count": record["renewal_count"],
                "max_renewals": record["max_renewals"],
                "last_used_at": iso(record["last_used_at"]) if record["last_used_at"] else None,
                "last_used_ip": "192.0.2.10" if record["last_used_at"] else None,
                "created_at": iso(record["created_at"]), "created_by": record["created_by"]}
        if admin_view:
            item["user"] = record["user"]
            item.pop("max_renewals")
        return item

    def _api(self, r: Request) -> Reply:
        m, p = r.method, r.path
        detail = re.fullmatch(r"/api/user/tokens/(\d+)", p)
        renew = re.fullmatch(r"/api/user/tokens/(\d+)/renew", p)
        admin_revoke = re.fullmatch(r"/api/admin/tokens/([^/]+)/(\d+)", p)
        admin_paths = {("POST", "/api/ldap/user"), ("DELETE", "/api/ldap/user"), ("PUT", "/api/ldap/group"),
                       ("POST", "/api/user/reset_password"), ("GET", "/api/admin/tokens")}
        caller = self._caller(r, admin=(m, p) in admin_paths or bool(admin_revoke))
        if caller is None:
            return NOT_AUTHORIZED
        if p == "/api/user/tokens/policy" and m == "GET":
            return _json(200, {"max_tokens_per_user": self.max_tokens, "max_lifetime_hours": 720,
                               "default_lifetime_hours": self.renewal_hours, "max_renewals": 1000,
                               "renewal_allowed": True, "require_expiration": False, "global_deny": {}})
        if p == "/api/user/tokens" and m == "GET":
            return _json(200, [self.entry(t) for t in self.active_tokens(caller)])
        if p == "/api/user/tokens" and m == "POST":
            return self._create_token(r, caller)
        if detail and m == "DELETE":
            record = self.tokens.get(int(detail.group(1)))
            if record is None or record["user"] != caller:
                return _json(404, "Token not found", success=False)
            if record["revoked"]:
                return _json(400, "Token already revoked", success=False)
            record["revoked"] = True
            return _json(200, "Token revoked")
        if renew and m == "POST":
            record = self.tokens.get(int(renew.group(1)))
            if record is None or record["user"] != caller:
                return _json(404, "Token not found", success=False)
            if not record["renewable"]:
                return _json(403, "Token is not renewable", success=False)
            record["expires_at"] = _now() + timedelta(hours=self.renewal_hours)
            record["renewal_count"] += 1
            return _json(200, {"id": record["id"], "name": record["name"], "expires_at": iso(record["expires_at"]),
                               "renewal_count": record["renewal_count"], "max_renewals": record["max_renewals"]})
        if p == "/api/ldap/sudo" and m == "GET":
            target = r.arg("user")
            if self.users.get(target, {}).get("sudo"):
                return _json(200, f"{target} has SUDO permissions")
            return _json(403, f"{target} does not have SUDO permissions", success=False)
        if p == "/api/ldap/user" and m == "GET":
            target = r.arg("user")
            found = target in self.users
            return _json(200, [[f"uid={target},ou=People,dc=example,dc=internal", {"uid": [target]}]] if found else [])
        if p == "/api/ldap/user" and m == "POST":
            return self._create_user(r)
        if p == "/api/ldap/user" and m == "DELETE":
            return self._delete_user(r)
        if p == "/api/ldap/users" and m == "GET":
            query = (r.arg("q") or "").strip()
            if len(query) >= 2:
                return _json(200, [{"username": u, "display_name": u} for u in sorted(self.users) if query in u])
            return _json(200, {u: f"uid={u},ou=People,dc=example,dc=internal" for u in self.users})
        if p == "/api/ldap/group" and m == "PUT":
            if self.external_directory:
                return _json(403, EXTERNAL_DIRECTORY, success=False)
            form = r.form()
            if form.get("user") not in self.users:
                return _error(f"User {form.get('user')} does not exist")
            if form.get("group") not in self.groups:
                return _error("Unable to modify group because of {'desc': 'No such object'}")
            self.groups[form["group"]].add(form["user"])
            return _json(200, "Group updated successfully")
        if p == "/api/user/reset_password" and m == "POST":
            form = r.form()
            if form.get("user") not in self.users:
                return _error(f"Unable to reset password for {form.get('user')} because No such object")
            self.users[form["user"]]["password"] = form.get("password")
            return _json(200, "Password updated correctly")
        if p == "/api/admin/tokens" and m == "GET":
            target = r.arg("user")
            return _json(200, [self.entry(t, admin_view=True) for t in self.active_tokens(target)])
        if admin_revoke and m == "DELETE":
            record = self.tokens.get(int(admin_revoke.group(2)))
            if record is None or record["user"] != admin_revoke.group(1):
                return _json(404, "Token not found", success=False)
            if record["revoked"]:
                return _json(400, "Token already revoked", success=False)
            record["revoked"] = True
            return _json(200, "Token revoked")
        if p == "/api/dcv/virtual_desktops/list" and m == "GET":
            if r.arg("is_active") not in ("true", "false"):
                return _error("is_active must be true or false", status=400)
            return _json(200, {u: d for u, d in self.desktops.items() if d["session_owner"] == caller})
        if p.startswith("/api/dcv/session_sharing/"):
            return self._sharing(r, caller)
        return Reply(404, "<!doctype html><title>404 Not Found</title>")

    # -- session sharing (EDH 26.11.0: the changes read the user from the portal session) ----------------

    def _count_grants(self, session_id, change: int) -> None:
        for desktop in self.desktops.values():
            if desktop["broker_session_id"] == session_id:
                desktop["active_grants_count"] = max(0, desktop["active_grants_count"] + change)

    def _sharing(self, r: Request, caller: str) -> Reply:
        m, p = r.method, r.path
        grant_detail = re.fullmatch(r"/api/dcv/session_sharing/grants/([^/]+)", p)
        if p == "/api/dcv/session_sharing/profiles" and m == "GET":
            return _json(200, self.profiles)
        if p == "/api/dcv/session_sharing/users/search" and m == "GET":
            query, exclude = (r.arg("q") or "").lower(), r.arg("exclude")
            return _json(200, [{"username": u, "display_name": u} for u in sorted(self.users)
                               if query in u and u != exclude])
        if p == "/api/dcv/session_sharing/grants" and m == "GET":
            session_id, guest = r.arg("session_id"), r.arg("guest_username")
            if not session_id and not guest:
                return _json(400, "session_id, guest_username, or all=true is required", success=False)
            return _json(200, [g for g in self.grants.values() if g["status"] == "ACTIVE"
                               and (not session_id or g["session_id"] == session_id)
                               and (not guest or g["guest_username"] == guest)])
        username = self._session_user(r)  # session.get("user", "") in EDH's handlers
        if p == "/api/dcv/session_sharing/grants" and m == "POST":
            body = r.json() or {}
            missing = [f for f in ("session_id", "guest_username", "profile_id", "expires_at") if not body.get(f)]
            if missing:
                return _json(400, f"Missing required fields: {missing}", success=False)
            owner = next((d["session_owner"] for d in self.desktops.values()
                          if d["broker_session_id"] == body["session_id"]), None)
            if owner is not None and owner != username:
                return _json(403, "Only the session owner or an admin can create shares", success=False)
            profile = next((x for x in self.profiles if x["pk"] == body["profile_id"]), None)
            if profile is None:
                return _json(404, "Profile not found", success=False)
            grant = {"pk": str(uuid.uuid4()), "sk": "GRANT", "session_id": body["session_id"],
                     "owner_username": username, "guest_username": body["guest_username"],
                     "profile_id": profile["pk"], "profile_name": profile["profile_name"],
                     "permissions": profile["permissions"], "unsupervised": bool(body.get("unsupervised")),
                     "status": "ACTIVE", "expires_at": body["expires_at"], "created_by": username,
                     "actor_role": "owner", "connection_token": "FAKE-GUEST-CONNECTION-TOKEN",
                     "owner_override_sent": "owner_username" in body}
            self.grants[grant["pk"]] = grant
            self._count_grants(grant["session_id"], +1)
            return _json(200, grant)
        if grant_detail and m == "DELETE":
            grant = self.grants.get(grant_detail.group(1))
            if grant is None:
                return _json(404, "Grant not found", success=False)
            if username not in (grant["owner_username"], grant["guest_username"]):
                return _json(403, "Only the session owner, the guest, or an admin can revoke this share",
                             success=False)
            grant["status"], grant["revoked_by"] = "REVOKED", username
            self._count_grants(grant["session_id"], -1)
            return _json(200, "Grant revoked")
        if p == "/api/dcv/session_sharing/link" and m == "POST":
            grant = self.grants.get((r.json() or {}).get("grant_id"))
            if grant is None or grant["status"] != "ACTIVE":
                return _json(404, "Grant not found or inactive", success=False)
            if grant["guest_username"] != username:
                return _json(403, "Not authorized for this grant", success=False)
            if not self.link_mode:
                return _json(403, "Link sharing is not enabled for this cluster", success=False)
            return _json(200, {"dcv_url": f"https://dcv.example.com/?authToken=FAKE-GUEST-LINK-TOKEN&username="
                                          f"{username}#{grant['session_id']}"})
        return Reply(404, "<!doctype html><title>404 Not Found</title>")

    def _create_token(self, r: Request, user: str) -> Reply:
        body = r.json() or {}
        permissions = body.get("permissions")
        if not body.get("name") or len(body["name"]) > 100:
            return _json(400, "Token name must be 1-100 characters", success=False)
        if not isinstance(permissions, dict) or not permissions.get("allow"):
            return _json(400, "permissions.allow is required and must be a non-empty object", success=False)
        active = self.active_tokens(user)
        if len(active) >= self.max_tokens:
            return Reply(409, {"success": False,
                               "message": f"Token limit reached ({self.max_tokens}). Revoke an existing token first.",
                               "existing_tokens": [{"name": t["name"], "hint": t["hint"]} for t in active]})
        lifetime = min(int(body.get("lifetime_hours") or 24), 720)
        token_id, token = self.issue_token(user, permissions, lifetime, bool(body.get("renewable", True)),
                                           body["name"])
        record = self.tokens[token_id]
        return _json(200, {"id": token_id, "token": token, "name": record["name"], "hint": record["hint"],
                           "permissions": permissions, "expires_at": iso(record["expires_at"]),
                           "renewable": record["renewable"]})

    def _create_user(self, r: Request) -> Reply:
        if self.external_directory:
            return _json(403, EXTERNAL_DIRECTORY, success=False)
        form = r.form()
        for name in ("user", "password", "sudoers", "email"):
            if form.get(name) is None:
                return _json(400, f"Missing parameter: {name}", success=False)
        user = form["user"]
        if not USER_RE.match(user):
            return _error(f"User {user} is not valid")
        user = user.lower()
        if user in self.users:
            return _error(f"Unable to create user, {user} already exist")
        self.users[user] = {"password": form["password"], "sudo": form["sudoers"] == "1", "email": form["email"],
                            "first_name": form.get("first_name"), "last_name": form.get("last_name"),
                            "shell": form.get("shell")}
        if self.soft_create_errors:
            return _error(f"User created with errors: ['Unable to add {user} to {user}edhgroup']")
        return _json(200, "User created")

    def _delete_user(self, r: Request) -> Reply:
        if self.external_directory:
            return _json(403, EXTERNAL_DIRECTORY, success=False)
        user = r.form().get("user")
        requester = r.header(HEADER_USER)
        if requester is None:
            return _json(400, f"Missing header: {HEADER_USER}", success=False)
        if requester == user:
            return _error("You cannot request to delete your own account")
        if user not in self.users:
            return _error(f"Unable to delete user, {user} does not seems to exist")
        del self.users[user]
        for members in self.groups.values():
            members.discard(user)
        for record in self.tokens.values():
            if record["user"] == user:
                record["revoked"] = True
        return _json(200, "Deleted user")


def _handler(fake: FakeEdh):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "FakeEDH/26.11.0"

        def log_message(self, format, *args):  # keep the test output clean
            pass

        def do_GET(self):
            fake.dispatch(self, "GET")

        def do_POST(self):
            fake.dispatch(self, "POST")

        def do_PUT(self):
            fake.dispatch(self, "PUT")

        def do_DELETE(self):
            fake.dispatch(self, "DELETE")

    return Handler


# ---------------------------------------------------------------------------------------------------------
# AWS Secrets Manager and OS keychain fakes
# ---------------------------------------------------------------------------------------------------------

def _client_error(code: str, operation: str):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class FakeSecretsManager:
    """The Secrets Manager calls that pai makes, with AWS's error codes."""

    def __init__(self):
        self.secrets: dict = {}
        self.calls: list = []

    def _get(self, name, operation, include_deleted=False):
        item = self.secrets.get(name)
        if item is None or (item["deleted"] and not include_deleted):
            raise _client_error("ResourceNotFoundException", operation)
        return item

    def get_secret_value(self, SecretId):
        self.calls.append(("get_secret_value", SecretId))
        return {"Name": SecretId, "SecretString": self._get(SecretId, "GetSecretValue")["value"]}

    def put_secret_value(self, SecretId, SecretString):
        self.calls.append(("put_secret_value", SecretId))
        self._get(SecretId, "PutSecretValue")["value"] = SecretString
        return {"Name": SecretId}

    def create_secret(self, Name, SecretString, Description=None, Tags=None):
        self.calls.append(("create_secret", Name))
        item = self.secrets.get(Name)
        if item is not None:
            raise _client_error("InvalidRequestException" if item["deleted"] else "ResourceExistsException",
                                "CreateSecret")
        self.secrets[Name] = {"value": SecretString, "tags": {t["Key"]: t["Value"] for t in Tags or []},
                              "description": Description, "deleted": False}
        return {"Name": Name}

    def describe_secret(self, SecretId):
        self.calls.append(("describe_secret", SecretId))
        item = self._get(SecretId, "DescribeSecret", include_deleted=True)
        out = {"Name": SecretId, "Tags": [{"Key": k, "Value": v} for k, v in item["tags"].items()]}
        if item["deleted"]:
            out["DeletedDate"] = _now()
        return out

    def delete_secret(self, SecretId, ForceDeleteWithoutRecovery=False, RecoveryWindowInDays=None):
        self.calls.append(("delete_secret", SecretId))
        self._get(SecretId, "DeleteSecret")
        if ForceDeleteWithoutRecovery:
            del self.secrets[SecretId]
        else:
            self.secrets[SecretId]["deleted"] = True
        return {"Name": SecretId}

    def restore_secret(self, SecretId):
        self.calls.append(("restore_secret", SecretId))
        self._get(SecretId, "RestoreSecret", include_deleted=True)["deleted"] = False
        return {"Name": SecretId}

    def tag_resource(self, SecretId, Tags):
        self.calls.append(("tag_resource", SecretId))
        self._get(SecretId, "TagResource")["tags"].update({t["Key"]: t["Value"] for t in Tags})
        return {}

    def list_secrets(self, Filters=None, MaxResults=None, NextToken=None):
        self.calls.append(("list_secrets", None))
        out = []
        for name, item in sorted(self.secrets.items()):
            if item["deleted"]:
                continue
            ok = True
            for flt in Filters or []:
                if flt["Key"] == "name":
                    ok = ok and any(name.startswith(v) for v in flt["Values"])
                elif flt["Key"] == "tag-key":
                    ok = ok and any(v in item["tags"] for v in flt["Values"])
            if ok:
                out.append({"Name": name, "Tags": [{"Key": k, "Value": v} for k, v in item["tags"].items()]})
        return {"SecretList": out}


class FakeCredentials:
    def __init__(self, method: str = "sso"):
        self.method = method


class FakeSsm:
    """The read-only SSM call that `pai edh login` makes (EDH's own record of its portal)."""

    def __init__(self):
        self.parameters: dict = {}
        self.calls: list = []
        self.fail = None  # an AWS error code, for example AccessDeniedException

    def get_parameters(self, Names):
        self.calls.append(("get_parameters", tuple(Names)))
        if self.fail:
            raise _client_error(self.fail, "GetParameters")
        return {"Parameters": [{"Name": n, "Value": self.parameters[n]} for n in Names if n in self.parameters],
                "InvalidParameters": [n for n in Names if n not in self.parameters]}


class FakeSession:
    """Stands in for ``boto3.session.Session``: credentials (or none), the Secrets Manager and SSM fakes."""

    def __init__(self, sm: FakeSecretsManager | None = None, method: str | None = "sso", ssm: FakeSsm | None = None):
        self.sm = sm or FakeSecretsManager()
        self.ssm = ssm or FakeSsm()
        self.credentials = FakeCredentials(method) if method else None

    def get_credentials(self):
        return self.credentials

    def client(self, service, **kwargs):
        assert service in ("secretsmanager", "ssm"), service
        return self.sm if service == "secretsmanager" else self.ssm


class FakeKeychain:
    """Emulates the macOS `security` commands that pai.edh.credentials runs (secrets arrive on stdin)."""

    def __init__(self):
        self.items: dict = {}
        self.commands: list = []

    def run(self, cmd, input_text=None, timeout=20):
        self.commands.append(list(cmd))
        if cmd[:2] == ["security", "-i"]:
            words = (input_text or "").split()
            if words and words[0] == "add-generic-password":
                args = dict(zip(words[1::1], words[2::1]))
                self.items[(args["-s"], args["-a"])] = args["-w"]
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 1, "", "unsupported")
        args = dict(zip(cmd[2::1], cmd[3::1]))
        key = (args.get("-s"), args.get("-a"))
        if cmd[1] == "find-generic-password":
            if key in self.items:
                return subprocess.CompletedProcess(cmd, 0, self.items[key] + "\n", "")
            return subprocess.CompletedProcess(cmd, 44, "", "The specified item could not be found.")
        if cmd[1] == "delete-generic-password":
            return subprocess.CompletedProcess(cmd, 0 if self.items.pop(key, None) is not None else 44, "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "unsupported")
