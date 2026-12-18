"""`pai edh login`, `whoami`, `logout` and `token`: an EDH identity for every user of the toolchain.

Onboarding takes two commands. An EDH administrator creates the account (`pai edh admin user add`, in
`pai.edh.cmd_users`), and the new user runs:

    pai edh login --user alice

Before anything is sent
    With AWS credentials that can read EDH's SSM parameters, the portal host must be one that EDH records for
    the cluster (``/edh/<cluster_id>/configuration/LoadBalancerDNSName`` or ``ControllerWebUIUrl``); a look-alike
    URL is refused (exit 2) before a stored token, a pasted token or a password goes to it. Without AWS access
    the check is skipped. A token that is still valid is reused (``--force`` replaces it), and the login is
    remembered on this machine also when the token came from Secrets Manager and was created on another one.

Password login (EDH 26.11.0 or later)
    1. `GET /ping` (anonymous) proves that the portal is reachable over a TLS connection that `pai.edh.tls`
       verified (system trust store, CA bundle or certificate pin) before the password is asked for.
    2. The password is read with getpass. It is never echoed, logged or stored, and it is not accepted as a
       flag or an environment variable.
    3. `POST /api/user/tokens/authenticate` exchanges it for a scoped API token in one step: the user name and
       the password in EDH's `X-EDH-USER` and `X-EDH-PASSWORD` request headers, on a verified connection, and
       the token request as JSON: the role's scope document from `pai/edh/scopes/<role>.json` unchanged and an
       explicit lifetime (720 hours and renewable for the `user` role, 8 hours and not renewable for the
       `operator` role). There is no portal session and no cookie. For the `operator` role, the new token then
       asks EDH whether its user is an administrator (`GET /api/ldap/sudo`), and is revoked at once if not.
    4. The token goes to the layered token store (`pai.edh.credentials`: AWS Secrets Manager when AWS
       credentials are available, else the OS keychain, else an owner-only file), and the user's previous
       CLI token of the same role is revoked with the new one. An operator-role token has its own state file
       and keychain entry on this computer and never goes to Secrets Manager, so an EDH admin who also works on
       desktops keeps their regular token (shared by their other computers) next to it.

Portal session (sharing changes only)
    `PortalSession` signs in to the portal itself (`POST /auth` with `Accept: application/json`, then the first
    page) for the sharing changes that EDH 26.11.0 accepts only from a portal session (`pai.edh.cmd_share`),
    and ends the session right after the one change (`GET /ping`).

SSO and MFA clusters
    Users without a directory password create the token on the portal page "My API Tokens" with the scope
    that `pai edh token scope` prints, and paste it into `pai edh login --token-stdin`.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import secrets
import socket
import stat
import sys
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import click

# Exit codes of the `pai edh` output contract (pai.edh.output).
EXIT_OK = 0
EXIT_ABORTED = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_EDH = 5
EXIT_TIMEOUT = 6
EXIT_TRANSPORT = 7
EXIT_CONFLICT = 8
EXIT_NAMES = {
    0: "ok", 1: "aborted", 2: "usage", 3: "auth", 4: "not-found", 5: "edh-error",
    6: "timeout", 7: "transport", 8: "conflict", 9: "checks-failed",
}

ROLES = ("user", "operator")
LIFETIME_HOURS = {"user": 720, "operator": 8}
RENEWABLE = {"user": True, "operator": False}
STORES = ("auto", "secretsmanager", "keychain", "file")
WRITABLE_LAYERS = ("secretsmanager", "keychain", "file")
MAX_PASSWORD_ATTEMPTS = 3
HTTP_TIMEOUT = 30
MAX_RESPONSE_BYTES = 1 << 20
DEFAULT_RENEWAL_HOURS = 24
SCOPE_DIR = Path(__file__).resolve().parent / "scopes"
ENV_TOKEN = "PAI_EDH_TOKEN"
# EDH's own record of its portal (SSM, under /edh/<cluster_id>/): the login refuses other hosts when it can read it.
PORTAL_SSM_KEYS = ("configuration/LoadBalancerDNSName", "configuration/ControllerWebUIUrl")

# EDH lowercases user names and accepts this pattern (USER_REGEX_PATTERN of the EDH web interface).
LOGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
# EDH tokens: "edh_" and 48 characters from letters, digits and !@#$%^&*-_=+.
TOKEN_FORMAT_RE = re.compile(r"^edh_[A-Za-z0-9!@#$%^&*_=+-]{48}$")
REQUEST_ID_RE = re.compile(r"\s*\(Request ID:\s*[^)]*\)\s*$")

# Endpoints these commands call with the user's token, beyond the doctor's built-in table ("{id}": any id).
REQUIRED_SCOPES = {
    "token list": [("GET", "/api/user/tokens")],
    "token renew": [("GET", "/api/user/tokens"), ("GET", "/api/user/tokens/policy"),
                    ("POST", "/api/user/tokens/{id}/renew")],
}

STORE_LABELS = {
    "env": "the PAI_EDH_TOKEN environment variable",
    "secretsmanager": "AWS Secrets Manager",
    "keychain": "the OS keychain",
    "file": "an owner-only file",
}


# Indirections that the tests replace.
def _read_password(prompt: str) -> str:
    return getpass.getpass(prompt)


def _interactive() -> bool:
    return sys.stdin.isatty()


def _redact(text) -> str:
    from pai.edh.credentials import redact

    return redact(str(text))


# ---------------------------------------------------------------------------------------------------------
# Scope documents
# ---------------------------------------------------------------------------------------------------------

def load_scope(role: str) -> dict:
    """The scope document of a role (`pai/edh/scopes/<role>.json`), exactly as it is sent to EDH."""
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}")
    with open(SCOPE_DIR / f"{role}.json", encoding="utf-8") as handle:
        return json.load(handle)


def scope_role(permissions) -> str:
    """`user` or `operator` when a token's permissions equal that role's scope document, else `custom`."""
    for role in ROLES:
        if permissions == load_scope(role):
            return role
    return "custom"


def _covers(pattern: str, methods, path: str, method: str) -> bool:
    path_ok = path.startswith(pattern[:-1]) if pattern.endswith("*") else path == pattern
    return path_ok and isinstance(methods, list) and ("*" in methods or method in methods)


def scope_gaps(permissions, role: str) -> tuple:
    """Compare a token's permissions with a role's scope document.

    Returns ``(missing, extra)``: the role's entries that the token cannot call, and the token's allow
    entries that the role does not contain, as ``"METHOD path"`` strings. Like EDH, a trailing ``*`` matches
    as a prefix and ``deny`` wins over ``allow``.
    """
    permissions = permissions if isinstance(permissions, dict) else {}
    allow = permissions.get("allow") if isinstance(permissions.get("allow"), dict) else {}
    deny = permissions.get("deny") if isinstance(permissions.get("deny"), dict) else {}
    wanted = load_scope(role)["allow"]
    missing = []
    for path, methods in wanted.items():
        for method in methods:
            denied = any(_covers(p, m, path, method) for p, m in deny.items())
            allowed = any(_covers(p, m, path, method) for p, m in allow.items())
            if denied or not allowed:
                missing.append(f"{method} {path}")
    extra = [f"{method} {path}" for path, methods in allow.items()
             for method in (methods if isinstance(methods, list) else []) if method not in wanted.get(path, ())]
    return missing, extra


def token_name(role: str) -> str:
    """`pai-cli-<host>-<6 hex>` (user role) or `pai-cli-admin-<host>-<6 hex>` (operator role)."""
    host = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().lower()).strip("-")[:40] or "host"
    prefix = "pai-cli-admin" if role == "operator" else "pai-cli"
    return f"{prefix}-{host}-{secrets.token_hex(3)}"


def token_hint(token: str) -> str:
    """EDH's own hint form of a token: the first 8 and the last 3 characters."""
    return f"{token[:8]}...{token[-3:]}" if token else ""


# ---------------------------------------------------------------------------------------------------------
# Invocation context, errors and output (the pai.edh/v1 contract)
# ---------------------------------------------------------------------------------------------------------

class Failure(Exception):
    """An expected end of a command, with an exit code, a message and an optional hint."""

    def __init__(self, code, message, hint=None, data=None, edh_status=None, request_id=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.data = data
        self.edh_status = edh_status
        self.request_id = request_id


def edh_text(err) -> str:
    """EDH's error text without the trailing request id."""
    text = getattr(err, "message", None) or (err.args[0] if getattr(err, "args", None) else "") or str(err)
    return REQUEST_ID_RE.sub("", str(text)).strip()


def failure_from_edh(err, hint=None) -> Failure:
    """Map an EdhError to the documented exit codes (the client's ``exit_code`` when it has one)."""
    status = getattr(err, "status", None)
    text = edh_text(err)
    code = getattr(err, "exit_code", None)
    if not isinstance(code, int):
        code = EXIT_TRANSPORT if not status else EXIT_AUTH if status in (401, 403) else \
            EXIT_NOT_FOUND if status == 404 else EXIT_USAGE if status == 400 else EXIT_EDH
    if status == 400 and "feature not available" in text.lower():
        code = EXIT_AUTH
    if hint is None and code == EXIT_AUTH:
        hint = "Run `pai edh login` if the token expired; ask an EDH administrator if access is missing."
    elif hint is None and code == EXIT_TRANSPORT:
        hint = "Check the portal URL, your network path to EDH and the TLS settings (edh.caBundle or edh.tlsPinSha256)."
    return Failure(code, text or "EDH request failed", hint=hint, edh_status=status,
                   request_id=getattr(err, "request_id", None))


class MemoryStore:
    """A token store that holds one record in memory: it never writes anything and never renews."""

    source = "memory"

    def __init__(self, record):
        self._record = record
        self.warnings: list = []

    def find(self, refresh: bool = False):
        return self._record

    def get(self, refresh: bool = False):
        if self._record is None:
            from pai.edh.client import EdhNotLoggedIn

            raise EdhNotLoggedIn(None, "not logged in to EDH: run `pai edh login`")
        return self._record

    def save(self, record, target=None):
        self._record = record
        return self.source

    def delete(self):
        self._record = None
        return []

    def renew_if_needed(self, client, now=None) -> bool:
        return False


class Invocation:
    """One `pai edh` command run: settings, output mode, warnings, confirmations and the exit code.

    ``ctx.obj`` is the `pai edh` group's dictionary (``cluster_id``, ``json``); tests may add ``settings``
    (an ``EdhSettings``). ``remembered=False`` leaves out what the last login remembered (``login`` applies it
    itself, after its own options).
    """

    def __init__(self, ctx, command: str, as_json: bool = False, remembered: bool = True):
        self.ctx = ctx
        self.command = command
        self.obj = ctx.obj if isinstance(ctx.obj, dict) else {}
        env_json = os.environ.get("PAI_EDH_OUTPUT", "").strip().lower() == "json"
        self.json = bool(as_json or self.obj.get("json") or env_json)
        self.warnings: list = []
        self._settings = None
        self._remembered = remembered
        self.uses_system_layer = False  # True when the settings came from the files (not injected by a test)

    # -- settings, store and client -----------------------------------------------------------------------

    def settings(self):
        if self._settings is None:
            injected = self.obj.get("settings")
            if injected is not None:
                self._settings = injected
            else:
                from pai.edh.config import load_settings

                try:
                    self._settings = load_settings(cluster_id=self.obj.get("cluster_id"),
                                                   remembered=self._remembered)
                    self.uses_system_layer = True
                except ValueError as exc:
                    raise Failure(EXIT_USAGE, f"EDH settings: {exc}",
                                  hint="See the edh block in config.json and the PAI_EDH_* variables.")
        return self._settings

    @staticmethod
    def store(settings, layers=None, role="user"):
        """The token store of a login role: ``user`` (regular tokens) or ``operator`` (an EDH admin's token, kept
        apart so that it never replaces the same person's regular token)."""
        from pai.edh.credentials import TokenStore

        return TokenStore(settings, layers=layers, role=role) if layers else TokenStore(settings, role=role)

    @staticmethod
    def client(settings, store):
        """EDH client on ``store``; it renews a stored token automatically when renewal is due."""
        from pai.edh.client import EdhClient

        return EdhClient(settings, store=store)

    def absorb(self, store) -> None:
        """Turn the token store's warnings into command warnings."""
        pending = getattr(store, "warnings", None)
        for message in list(pending or []):
            self.warn(message)
        if pending:
            pending.clear()

    # -- messages -----------------------------------------------------------------------------------------

    def warn(self, message) -> None:
        text = _redact(message)
        if text in self.warnings:
            return
        self.warnings.append(text)
        if not self.json:
            click.secho(f"warning: {text}", fg="yellow", err=True)

    def note(self, message) -> None:
        if not self.json:
            click.echo(_redact(message), err=True)

    def confirm(self, question: str, yes: bool) -> None:
        """Ask before a change. Without a terminal (or with --json) --yes is required."""
        if yes:
            return
        if self.json or not _interactive():
            raise Failure(EXIT_USAGE, "this command needs confirmation: re-run it with --yes",
                          hint="Confirmation prompts need an interactive terminal; --json never prompts.")
        if not click.confirm(_redact(question), default=False, err=True):
            raise Failure(EXIT_ABORTED, "aborted, nothing was changed")

    # -- execution ----------------------------------------------------------------------------------------

    def run(self, fn) -> None:
        """Run fn() -> (data, lines), render the result and exit with the documented code."""
        from pai.edh.client import EdhError
        from pai.edh.config import EdhConfigError

        try:
            data, lines = fn()
        except Failure as exc:
            self._finish_error(exc)
        except EdhError as exc:
            self._finish_error(failure_from_edh(exc))
        except EdhConfigError as exc:
            self._finish_error(Failure(EXIT_USAGE, str(exc)))
        except (ConnectionError, socket.timeout) as exc:  # the client maps its own; these come from elsewhere
            self._finish_error(Failure(EXIT_TRANSPORT, f"network error: {exc}"))
        except OSError as exc:
            self._finish_error(Failure(EXIT_EDH, f"local error: {exc}",
                                       hint="Check the permissions of the pai state directory and the keychain."))
        else:
            self._finish_ok(data, lines)

    def _emit(self, data, error=None) -> None:
        from pai.edh.output import emit

        emit(data, "json", command=self.command, warnings=self.warnings, error=error, ok=error is None)

    def _finish_ok(self, data, lines) -> None:
        if self.json:
            self._emit(data)
            return
        for line in lines or ():
            click.echo(_redact(line))

    def _finish_error(self, exc: Failure) -> None:
        message = _redact(exc.message)
        if self.json:
            error = {"code": EXIT_NAMES.get(exc.code, "error"), "exit": exc.code, "message": message}
            if exc.hint:
                error["hint"] = _redact(exc.hint)
            if exc.edh_status:
                error["edh_status"] = exc.edh_status
            if exc.request_id:
                error["edh_request_id"] = exc.request_id
            self._emit(exc.data, error)
        else:
            click.secho(f"error: {message}", fg="red", err=True)
            if exc.hint:
                click.echo(_redact(exc.hint), err=True)
            if exc.request_id:
                click.echo(f"EDH request id: {exc.request_id}", err=True)
        self.ctx.exit(exc.code)


def json_option(f):
    return click.option("--json", "as_json", is_flag=True, default=False,
                        help="Print one JSON document (envelope pai.edh/v1) instead of text.")(f)


def yes_option(f):
    return click.option("--yes", "-y", is_flag=True, default=False,
                        help="Do not ask for confirmation (required without a terminal).")(f)


def login_name(value) -> str:
    """Validate a user name the way EDH does, lowercased (EDH stores user names in lower case)."""
    name = (value or "").strip().lower()
    if not LOGIN_NAME_RE.match(name):
        raise Failure(EXIT_USAGE, f"invalid EDH user name {value!r}",
                      hint="User names start with a letter or digit and use only a-z, 0-9, '.', '_' and '-' "
                           "(at most 32 characters).")
    return name


def where_stored(layer: str, store=None) -> str:
    label = STORE_LABELS.get(layer, layer)
    try:
        if store is not None and layer == "secretsmanager" and store.secret_id():
            return f"{label} ({store.secret_id()})"
        if store is not None and layer == "file" and store.state_path():
            return f"{label} ({store.state_path()})"
    except Exception:  # describing the location must never fail a command
        pass
    return label


def find_token(tokens, record):
    """The entry of ``GET /api/user/tokens`` that describes ``record`` (by id, else by EDH's hint)."""
    items = [t for t in tokens if isinstance(t, dict)] if isinstance(tokens, list) else []
    if record.token_id is not None:
        for item in items:
            if item.get("id") == record.token_id:
                return item
    hint = token_hint(record.token)
    for item in items:
        if item.get("hint") == hint:
            return item
    return None


def token_view(item: dict, current: bool = False) -> dict:
    """Allow-listed token fields; never the token, the client IP or the raw permissions."""
    view = {key: item.get(key) for key in ("id", "name", "hint", "expires_at", "renewable", "renewal_count",
                                           "max_renewals", "created_at", "last_used_at")}
    view.update({"scope": scope_role(item.get("permissions")), "current": bool(current)})
    return view


def hours_left(expires_at):
    from pai.edh.credentials import parse_time, utcnow

    try:
        expires = parse_time(expires_at)
    except ValueError:
        return None
    return None if expires is None else round((expires - utcnow()).total_seconds() / 3600, 1)


def when(expires_at) -> str:
    from pai.edh.credentials import format_time, parse_time

    try:
        expires = parse_time(expires_at)
    except ValueError:
        return str(expires_at)
    return format_time(expires) if expires else "never (no expiry)"


# ---------------------------------------------------------------------------------------------------------
# Portal web session (the reachability check before a password prompt, and the sharing changes)
# ---------------------------------------------------------------------------------------------------------

class Reply:
    """One portal answer: status, headers and body (JSON parsed on demand)."""

    def __init__(self, status: int, headers, raw: bytes):
        self.status = status
        self.headers = headers
        self.raw = raw or b""

    def json(self):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return None
        try:
            return json.loads(self.raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None

    @property
    def message(self) -> str:
        payload = self.json()
        text = payload.get("message") if isinstance(payload, dict) else None
        return REQUEST_ID_RE.sub("", str(text if text is not None else f"HTTP {self.status}")).strip()

    @property
    def location(self) -> str:
        return self.headers.get("Location") or ""


class PortalSession:
    """An EDH portal web session, for the sharing changes that EDH accepts only from one (``cmd_share``).

    Requests go through ``pai.edh.client.HttpsTransport``: one new connection per request to the configured
    origin, verified by ``pai.edh.tls`` during the handshake (chain and host name, or the pin) before any
    byte is sent; redirects are never followed. Cookies live in a dictionary in memory and go only to this
    origin; ``close`` ends the session on the server and forgets them.
    """

    def __init__(self, settings, transport=None, timeout: float = HTTP_TIMEOUT):
        from pai import __version__
        from pai.edh.client import HttpsTransport

        self._transport = transport or HttpsTransport(settings)
        self._host = urlsplit(settings.endpoint).hostname
        self._timeout = timeout
        self._cookies: dict = {}
        self._agent = f"pai-cli/{__version__} (edh)"

    def request(self, method: str, path: str, form=None, body=None) -> Reply:
        headers = {"Accept": "application/json", "Accept-Language": "en", "User-Agent": self._agent,
                   "X-Requested-With": "XMLHttpRequest"}
        data = None
        if form is not None:
            data = urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self._cookies:
            headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in self._cookies.items())
        status, rheaders, raw = self._transport.send(method, path, headers, data, self._timeout,
                                                     MAX_RESPONSE_BYTES)
        data = None
        for header in (rheaders.get_all("Set-Cookie") or ()) if hasattr(rheaders, "get_all") else ():
            self._keep_cookie(header)
        return Reply(status, rheaders, raw)

    def _keep_cookie(self, header: str) -> None:
        first, _, attributes = header.partition(";")
        name, sep, value = first.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not name:
            return
        max_age = re.search(r"(?i)\bmax-age\s*=\s*(-?\d+)", attributes)
        if not value or (max_age and int(max_age.group(1)) <= 0):
            self._cookies.pop(name, None)
        else:
            self._cookies[name] = value

    # -- login steps --------------------------------------------------------------------------------------

    def check(self) -> None:
        """Reach the portal over verified TLS before asking for a password (`GET /ping`, no session yet)."""
        reply = self.request("GET", "/ping")
        if reply.status >= 500:
            raise Failure(EXIT_EDH, f"the EDH portal answered HTTP {reply.status}",
                          hint="EDH may be restarting; retry in a few minutes.")

    def authenticate(self, user: str, read_password, inv: Invocation) -> dict:
        """`POST /auth`, with at most three password prompts. Returns EDH's JSON answer."""
        for attempt in range(1, MAX_PASSWORD_ATTEMPTS + 1):
            password = read_password(f"EDH password for {user}: ")
            if not password:
                raise Failure(EXIT_USAGE, "no password entered")
            try:
                reply = self.request("POST", "/auth", form={"user": user, "password": password})
            finally:
                password = None
            payload = reply.json()
            if reply.status == 200 and isinstance(payload, dict) and payload.get("success") is True:
                return payload
            if reply.status == 401 and payload is not None:
                if attempt < MAX_PASSWORD_ATTEMPTS:
                    inv.warn("EDH did not accept the user name or password; try again")
                    continue
                raise Failure(EXIT_AUTH, f"EDH did not accept the user name or password "
                                         f"({MAX_PASSWORD_ATTEMPTS} attempts)",
                              hint="Use the user name and password of the EDH portal. If logins are limited "
                                   "to directory groups, ask an EDH administrator to add you to an allowed group.")
            if reply.status == 400 and payload is not None:
                raise Failure(EXIT_USAGE, f"EDH refused the login request: {reply.message}")
            if 300 <= reply.status < 400 or payload is None:
                raise Failure(EXIT_EDH, "the portal did not answer the programmatic login",
                              hint="pai edh login needs EDH 26.11.0 or later, and the endpoint must be the "
                                   "EDH portal itself (https://host), not a proxy or a sign-in page.")
            raise Failure(EXIT_EDH, f"login failed: HTTP {reply.status}: {reply.message}")
        raise Failure(EXIT_AUTH, "login failed")  # pragma: no cover - the loop returns or raises

    def open_api_access(self) -> None:
        """Load the first portal page, which sets up the session's API access."""
        reply = self.request("GET", "/")
        if 300 <= reply.status < 400:
            target = urlsplit(reply.location)
            if target.path.startswith("/login") or (target.hostname and target.hostname != self._host):
                raise Failure(EXIT_AUTH, "EDH did not keep the portal session after the login",
                              hint="The endpoint must be the EDH portal itself; a proxy in between may drop "
                                   "the session cookie.")

    def close(self) -> None:
        """End the portal session (`GET /ping` clears it on the server) and forget the cookie."""
        try:
            if self._cookies:
                self.request("GET", "/ping")
        except Exception:  # best effort: EDH expires the session anyway
            pass
        finally:
            self._cookies.clear()


# ---------------------------------------------------------------------------------------------------------
# login
# ---------------------------------------------------------------------------------------------------------

def _login_layers(role: str, choice: str) -> tuple:
    """Token store layers for a new token. Operator-role tokens stay on this machine by default."""
    if choice == "auto":
        return ("keychain", "file") if role == "operator" else WRITABLE_LAYERS
    if choice == "file":
        return ("file",)
    return (choice, "file")  # the file layer remembers the user name and the token metadata


def _previous_token(inv: Invocation, settings, role: str = "user"):
    """The token of this role that this user already has in a writable store on this machine, and its layer. A
    login of one role never sees, revokes or removes the token of the other role."""
    store = inv.store(settings, layers=WRITABLE_LAYERS, role=role)
    try:
        record = store.find()
    except Exception as exc:  # another user's or cluster's token, or an unreadable store: the login replaces it
        from pai.edh.config import EdhConfigError

        if not isinstance(exc, EdhConfigError):
            inv.warn(f"could not read the stored token ({type(exc).__name__}); continuing with a new login")
        record = None
    inv.absorb(store)
    if record is None or record.user != settings.user:
        return None, None
    return record, store.source


def _drop_shadowed(inv: Invocation, settings, old_layer, new_layer, role: str = "user") -> None:
    """Remove the previous token (of the same role) from a store layer that would otherwise hide the new one."""
    if not old_layer or old_layer == new_layer or old_layer == "file":
        return  # every save rewrites the file layer
    try:
        inv.store(settings, layers=(old_layer,), role=role).delete()
    except Exception as exc:
        inv.warn(f"could not remove the previous token from {STORE_LABELS.get(old_layer, old_layer)} "
                 f"({type(exc).__name__}); run `pai edh logout`, then `pai edh login` if commands use the old token")


def _save(inv: Invocation, store, record, choice: str, undo=None) -> str:
    target = None if choice == "auto" else choice
    try:
        layer = store.save(record, target=target)
    except Exception as exc:
        undone = undo() if undo else "failed"
        inv.absorb(store)
        raise Failure(EXIT_EDH, f"the token could not be stored: {exc}"
                                + ("; it was revoked again" if undone in ("revoked", "gone") else ""),
                      hint="Choose another store with --store keychain or --store file, or refresh the AWS "
                           "credentials for Secrets Manager.")
    inv.absorb(store)
    return layer


def _result(settings, record, role, layer, store, revoked, reused):
    expires = when(record.expires_at)
    data = {
        "user": record.user,
        "cluster_id": settings.cluster_id,
        "endpoint": settings.endpoint,
        "role": role,
        "reused": reused,
        "store": layer,
        "api_token": {"id": record.token_id, "name": record.name, "hint": record.hint,
                      "expires_at": None if expires.startswith("never") else expires,
                      "renewable": record.renewable},
        "revoked_token_ids": list(revoked),
    }
    if reused:
        lines = [f"Already logged in to {settings.cluster_id} as {record.user}: token {record.hint}, valid until "
                 f"{expires}, in {where_stored(layer, store)}.", "Use --force to replace it."]
    else:
        lines = [f"Logged in to {settings.cluster_id} as {record.user} ({role} role).",
                 f"Token {record.hint} is valid until {expires}; it is stored in {where_stored(layer, store)}."]
        if record.renewable:
            lines.append("pai renews it automatically while you use it.")
        elif role == "operator":
            lines.append("Operator tokens are not renewable: log in again with --role operator when it expires.")
    return data, lines


def _check_reuse(inv, settings, previous, layer, role):
    """A result when the stored token is still valid with the requested role's scope, else None."""
    from pai.edh.client import EdhAuthError, EdhNotFound

    client = inv.client(settings, MemoryStore(previous))
    try:
        tokens = client.request("GET", "/api/user/tokens")
    except (EdhAuthError, EdhNotFound):
        return None  # expired, revoked or out of scope: log in again
    entry = find_token(tokens, previous)
    if entry is None or scope_role(entry.get("permissions")) != role:
        return None
    left = hours_left(entry.get("expires_at"))
    if left is not None and left < 1:
        return None
    # Remember on this machine what this login verified, also when the token came from Secrets Manager and was
    # created on another computer: the user, portal, cluster and pin go into the state file (the token stays
    # where it is), so every later command here needs no configuration.
    from pai.edh.credentials import parse_time

    previous.endpoint, previous.cluster_id = settings.endpoint, settings.cluster_id
    previous.tls_pin_sha256 = settings.tls_pin_sha256
    previous.token_id = previous.token_id if previous.token_id is not None else entry.get("id")
    try:
        previous.expires_at = parse_time(entry.get("expires_at")) or previous.expires_at
    except ValueError:
        pass
    store = inv.store(settings, layers=(layer, "file"), role=role)
    try:
        store.remember(previous, layer)
    except OSError as exc:
        inv.warn(f"the login could not be remembered on this computer ({type(exc).__name__}); later commands "
                 "need PAI_EDH_ENDPOINT, PAI_EDH_CLUSTER and PAI_EDH_USER")
    inv.absorb(store)
    return _result(settings, previous, role, layer, store, [], reused=True)


SUDO_PATH = "/api/ldap/sudo"  # EDH's administrator flag of a user (200: administrator, 403: not)
LIMIT_HINT = "Revoke an unused token on the portal page My API Tokens, then run `pai edh login` again."
OLD_EDH_HINT = ("pai edh login needs EDH 26.11.0 or later, and the endpoint must be the EDH portal itself "
                "(https://host), not a proxy or a sign-in page. Or create a token on the portal page My API Tokens "
                "and pass it with --token-stdin.")


def _revoke_with(client, token_id) -> str:
    """Revoke one of the user's own tokens through ``client``: ``revoked``, ``gone`` (already) or ``failed``."""
    from pai.edh.client import EdhError

    try:
        client.request("DELETE", f"/api/user/tokens/{int(token_id)}")
    except EdhError as exc:
        return "gone" if exc.status in (400, 404) else "failed"
    except (OSError, TypeError, ValueError):
        return "failed"
    return "revoked"


def _token_hints(body) -> list:
    tokens = body.get("existing_tokens") if isinstance(body, dict) else None
    return [{"name": t.get("name"), "hint": t.get("hint")} for t in tokens or [] if isinstance(t, dict)]


def _exchange_failure(exc) -> Failure:
    """A refused password exchange other than a wrong password or the token limit."""
    from pai.edh.client import (EdhAuthError, EdhFeatureUnavailable, EdhNotFound, EdhProtocolError,
                                EdhValidationError)

    text = edh_text(exc)
    if isinstance(exc, EdhFeatureUnavailable):
        return Failure(EXIT_AUTH, f"EDH API tokens are not available for this user: {text}", edh_status=exc.status,
                       hint="Ask an EDH administrator to enable My API Tokens for you.")
    if isinstance(exc, EdhAuthError) and exc.status == 403:
        return Failure(EXIT_AUTH, f"EDH's token policy refused the scope: {text}", edh_status=403,
                       hint="Ask an EDH administrator to review the token policy's global deny list.")
    if isinstance(exc, (EdhNotFound, EdhProtocolError)):
        return Failure(EXIT_EDH, "the portal did not answer the password exchange "
                                 "(POST /api/user/tokens/authenticate)", edh_status=exc.status, hint=OLD_EDH_HINT)
    if isinstance(exc, EdhValidationError) and (exc.status or 0) < 500:
        return Failure(EXIT_USAGE, f"EDH refused the token request: {text}", edh_status=exc.status)
    return failure_from_edh(exc)


def _password_token(inv, settings, client, user, request, previous, revoked) -> dict:
    """``POST /api/user/tokens/authenticate`` with at most three password prompts; returns EDH's token object.

    The password goes out once per attempt, in a request header on the verified connection, and is dropped
    right after. When the user already holds EDH's maximum number of tokens, this computer's previous token is
    revoked with its own credentials to make room, and the same password is sent once more.
    """
    from pai.edh.client import EdhAuthError, EdhConflict, EdhError

    password = None
    try:
        for attempt in range(1, MAX_PASSWORD_ATTEMPTS + 1):
            password = _read_password(f"EDH password for {user}: ")
            if not password:
                raise Failure(EXIT_USAGE, "no password entered")
            try:
                return client.password_login(user, password, request)
            except EdhConflict as limit:
                if not limit.token_limit:
                    raise _exchange_failure(limit) from None
                if previous is None or previous.token_id is None or \
                        _revoke_with(inv.client(settings, MemoryStore(previous)), previous.token_id) == "failed":
                    raise Failure(EXIT_AUTH, edh_text(limit), data={"existing_tokens": _token_hints(limit.body)},
                                  hint=LIMIT_HINT) from None
                revoked.append(previous.token_id)  # this computer's old token makes room for the new one
                try:
                    return client.password_login(user, password, request)
                except EdhConflict as again:
                    if again.token_limit:
                        raise Failure(EXIT_AUTH, edh_text(again), data={"existing_tokens": _token_hints(again.body)},
                                      hint=LIMIT_HINT) from None
                    raise _exchange_failure(again) from None
                except EdhError as again:  # the retry is not covered by the handlers below
                    raise _exchange_failure(again) from None
            except EdhAuthError as exc:
                if exc.status != 401:
                    raise _exchange_failure(exc) from None
                if attempt < MAX_PASSWORD_ATTEMPTS:
                    inv.warn("EDH did not accept the user name or password; try again")
                    continue
                raise Failure(EXIT_AUTH, f"EDH did not accept the user name or password "
                                         f"({MAX_PASSWORD_ATTEMPTS} attempts)",
                              hint="Use the user name and password of the EDH portal. If logins are limited to "
                                   "directory groups, ask an EDH administrator to add you to an allowed group.") \
                    from None
            except EdhError as exc:
                raise _exchange_failure(exc) from None
            finally:
                password = None
    finally:
        password = None
    raise Failure(EXIT_AUTH, "login failed")  # pragma: no cover - the loop returns or raises


def _require_administrator(client, user, record) -> None:
    """For the operator role: the new token asks EDH whether its user is an administrator, else it is revoked."""
    from pai.edh.client import EdhAuthError, EdhError

    try:
        client.request("GET", SUDO_PATH, params={"user": user})
        return
    except EdhAuthError as exc:
        refused = exc.status == 403
    except EdhError:
        refused = False
    undone = _revoke_with(client, record.token_id)
    gone = "; the new token was revoked again" if undone in ("revoked", "gone") else \
        f"; revoke the new token {record.hint} on the portal page My API Tokens"
    if refused:
        raise Failure(EXIT_AUTH, f"{user} is not an EDH administrator{gone}",
                      hint="The operator role needs an EDH admin account; use --role user for a regular token.")
    raise Failure(EXIT_AUTH, f"EDH did not confirm that {user} is an EDH administrator{gone}",
                  hint="Retry once; the operator role needs an EDH admin account.")


def _login_with_password(inv, settings, user, role, choice, previous, previous_layer):
    from pai.edh.credentials import TokenRecord

    if not _interactive():
        raise Failure(EXIT_USAGE, "the password prompt needs a terminal",
                      hint="Run `pai edh login` in a terminal, or pass a token created on the portal page "
                           "My API Tokens with --token-stdin.")
    request = {"name": token_name(role), "permissions": load_scope(role),
               "lifetime_hours": LIFETIME_HOURS[role], "renewable": RENEWABLE[role]}
    store = inv.store(settings, layers=_login_layers(role, choice), role=role)
    PortalSession(settings).check()  # reach the portal over verified TLS before the password is asked for
    revoked = []
    created = _password_token(inv, settings, inv.client(settings, MemoryStore(None)), user, request, previous,
                              revoked)
    record = TokenRecord(user=user, token=created["token"], token_id=created.get("id"),
                         expires_at=created.get("expires_at"), name=created.get("name"),
                         renewable=created.get("renewable"), endpoint=settings.endpoint,
                         tls_pin_sha256=settings.tls_pin_sha256, cluster_id=settings.cluster_id)
    created = None
    own = inv.client(settings, MemoryStore(record))  # the new token; a memory store never renews or writes
    if role == "operator":
        _require_administrator(own, user, record)
    layer = _save(inv, store, record, choice, undo=lambda: _revoke_with(own, record.token_id))
    if previous is not None and previous.token_id not in (None, record.token_id) \
            and previous.token_id not in revoked:
        if _revoke_with(own, previous.token_id) == "failed":
            inv.warn(f"could not revoke the previous token {previous.hint}; revoke it on the portal page "
                     "My API Tokens")
        else:
            revoked.append(previous.token_id)
    _drop_shadowed(inv, settings, previous_layer, layer, role)
    return _result(settings, record, role, layer, store, revoked, reused=False)


def _read_token() -> str:
    if _interactive():
        value = _read_password("Paste the EDH API token (input is hidden): ")
    else:
        value = sys.stdin.readline()
    return (value or "").strip()


def _login_with_token(inv, settings, user, role, choice, previous, previous_layer):
    from pai.edh.client import EdhAuthError, EdhError, EdhNotFound
    from pai.edh.credentials import TokenRecord, parse_time

    token = _read_token()
    if not TOKEN_FORMAT_RE.match(token):
        raise Failure(EXIT_USAGE, "this is not an EDH API token (edh_ followed by 48 characters)",
                      hint="Copy the token from the portal page My API Tokens right after creating it.")
    record = TokenRecord(user=user, token=token, endpoint=settings.endpoint,
                         tls_pin_sha256=settings.tls_pin_sha256, cluster_id=settings.cluster_id)
    token = None
    client = inv.client(settings, MemoryStore(record))
    try:
        tokens = client.request("GET", "/api/user/tokens")
    except (EdhAuthError, EdhNotFound):
        raise Failure(EXIT_AUTH, f"EDH refused this token for {user}",
                      hint="Check the user name. The token must be valid, belong to this user and allow "
                           "GET /api/user/tokens: create it with the scope from `pai edh token scope`.")
    entry = find_token(tokens, record)
    if entry is None:
        raise Failure(EXIT_AUTH, f"EDH does not list this token among the active tokens of {user}")
    record.token_id = entry.get("id")
    record.expires_at = parse_time(entry.get("expires_at"))
    record.name = entry.get("name")
    record.renewable = entry.get("renewable")
    missing, extra = scope_gaps(entry.get("permissions"), role)
    if missing:
        inv.warn(f"the token cannot call {len(missing)} endpoint(s) that pai uses for the {role} role "
                 f"(for example {missing[0]}); create it with the scope from `pai edh token scope --role {role}`")
    if extra:
        inv.warn(f"the token can call {len(extra)} endpoint(s) that pai does not use (for example {extra[0]}); "
                 f"prefer the exact scope from `pai edh token scope --role {role}`")
    if record.expires_at is None:
        inv.warn("the token never expires; prefer a token with an expiry of 30 days or less")
    store = inv.store(settings, layers=_login_layers(role, choice), role=role)
    layer = _save(inv, store, record, choice)
    revoked = []
    if previous is not None and previous.token_id not in (None, record.token_id):
        try:
            client.request("DELETE", f"/api/user/tokens/{previous.token_id}")
            revoked.append(previous.token_id)
        except EdhError:
            inv.warn(f"could not revoke the previous token {previous.hint}; revoke it on the portal page "
                     "My API Tokens")
    _drop_shadowed(inv, settings, previous_layer, layer, role)
    return _result(settings, record, role, layer, store, revoked, reused=False)


def _owner_only(path: Path) -> bool:
    """True when neither the file nor its directory is open to other users (POSIX; always True on Windows)."""
    if os.name == "nt":
        return True
    return all(stat.S_IMODE(p.stat().st_mode) & 0o077 == 0 for p in (path, path.parent))


def _remembered(inv, settings, role: str = "user") -> dict:
    """What the last login on this machine remembered for this cluster: user, endpoint and certificate pin. The
    state of the login's own role first, else that of the other role.

    Only an owner-only state file counts: anyone else who could change it could point the next login, and its
    password prompt, at another server.
    """
    try:
        paths = [inv.store(settings, layers=("file",), role=r).state_path()
                 for r in (role, *(r for r in ROLES if r != role))]
        path = next((p for p in paths if p and p.is_file()), None)
        if path is None:
            return {}
        if not _owner_only(path):
            inv.warn(f"ignoring {path}: other users can access it (pai edh login rewrites it with mode 0600)")
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # an unreadable state file only means nothing is remembered
        return {}
    return data if isinstance(data, dict) else {}


def _login_settings(inv, endpoint, cluster_id, tls_pin, role="user"):
    """Settings for the login: options first, then the configuration, then what the last login remembered, then the
    system layer that PAI's desktop setup writes (``/etc/pai/config.json``, only for its own cluster)."""
    from pai.edh import tls
    from pai.edh.config import CLUSTER_ID_RE, apply_system_layer, validate_endpoint

    settings = inv.settings()
    changes = {}
    if cluster_id:
        if not CLUSTER_ID_RE.match(cluster_id):
            raise Failure(EXIT_USAGE, f"invalid EDH cluster id {cluster_id!r}")
        changes["cluster_id"] = cluster_id
    if endpoint:
        changes["endpoint"] = validate_endpoint(endpoint)
    if tls_pin:
        changes["tls_pin_sha256"] = tls.normalize_pin(tls_pin)
    settings = replace(settings, **changes)
    memory = _remembered(inv, settings, role)
    if not settings.cluster_id and CLUSTER_ID_RE.match(str(memory.get("cluster_id") or "")):
        settings = replace(settings, cluster_id=memory["cluster_id"])
    if not settings.endpoint and memory.get("endpoint"):
        settings = replace(settings, endpoint=validate_endpoint(memory["endpoint"]))
    if not settings.tls_pin_sha256 and not settings.ca_bundle and memory.get("tls_cert_sha256") \
            and memory.get("endpoint") and urlsplit(memory["endpoint"]).hostname == settings.host:
        settings = replace(settings, tls_pin_sha256=tls.normalize_pin(memory["tls_cert_sha256"]))
    if inv.uses_system_layer:
        settings = apply_system_layer(settings)
    return settings, memory


def registered_portal_hosts(settings) -> set | None:
    """The portal host names that EDH records for its cluster in SSM, read with the caller's AWS credentials.

    ``/edh/<cluster_id>/configuration/LoadBalancerDNSName`` and the host of ``.../ControllerWebUIUrl`` are
    EDH-owned keys that only EDH's own procedures change (a custom DNS name included). Returns None
    when they cannot be read: no AWS SDK, credentials, Region or permission, or no such parameters.
    """
    if not settings.cluster_id:
        return None
    from pai.edh import credentials

    prefix = f"/edh/{settings.cluster_id}/"
    try:
        session = credentials._aws_session(settings.aws_profile, settings.region)
        if session.get_credentials() is None:
            return None
        reply = session.client("ssm").get_parameters(Names=[prefix + key for key in PORTAL_SSM_KEYS])
    except Exception:  # noqa: BLE001 - read-only and optional: without AWS access the check is skipped
        return None
    hosts = set()
    for param in reply.get("Parameters") or []:
        value = str(param.get("Value") or "").strip()
        host = urlsplit(value if "://" in value else f"https://{value}").hostname or ""
        if host:
            hosts.add(host.lower().rstrip("."))
    return hosts or None


def _check_portal(settings) -> None:
    """Refuse a portal URL that EDH does not record for the cluster, before any secret goes to it."""
    hosts = registered_portal_hosts(settings)
    host = (settings.host or "").lower().rstrip(".")
    if hosts is None or host in hosts:
        return
    raise Failure(EXIT_USAGE, f"the portal URL differs from the EDH cluster's own entry: cluster "
                              f"{settings.cluster_id} records {', '.join(sorted(hosts))}, not {host}",
                  hint=f"Nothing was sent to {host}. Use the portal URL that EDH records "
                       f"(/edh/{settings.cluster_id}/configuration/LoadBalancerDNSName), or ask an EDH administrator: "
                       "EDH's procedure for a new DNS name also updates that entry.")


def _login(inv, user_name, role, choice, token_stdin, force, endpoint=None, cluster_id=None, tls_pin=None):
    from pai.edh import tls

    if role == "operator" and choice == "secretsmanager":
        raise Failure(EXIT_USAGE, "operator tokens stay on this computer: use --store keychain or --store file",
                      hint="An EDH admin's operator token is short-lived and never shared through AWS Secrets "
                           "Manager; your regular token stays where it is.")
    settings, memory = _login_settings(inv, endpoint, cluster_id, tls_pin, role)
    remembered = memory.get("user") if isinstance(memory.get("user"), str) else None
    name = user_name or settings.user or remembered
    if not name:
        if inv.json or not _interactive():
            raise Failure(EXIT_USAGE, "no EDH user name", hint="Pass --user NAME (or set PAI_EDH_USER).")
        name = click.prompt("EDH user name", err=True)
    user = login_name(name)
    settings = replace(settings, user=user)
    if not settings.endpoint:
        raise Failure(EXIT_USAGE, "the EDH portal URL is not set",
                      hint="Pass --endpoint https://<portal> (pai remembers it), or set PAI_EDH_ENDPOINT or "
                           "edh.endpoint in config.json (`pai edh init` writes the team's settings once).")
    if not settings.cluster_id:
        raise Failure(EXIT_USAGE, "the EDH cluster id is not set",
                      hint="Pass --cluster-id <cluster id> (pai remembers it), or set PAI_EDH_CLUSTER or "
                           "edh.clusterId in config.json.")
    inv._settings = settings
    inv.note(f"EDH portal {settings.endpoint} (cluster {settings.cluster_id}; TLS: {tls.describe(settings)})")
    _check_portal(settings)  # before a stored token, a pasted token or a password goes anywhere
    if os.environ.get(ENV_TOKEN):
        inv.warn(f"{ENV_TOKEN} is set: pai edh commands use it instead of the stored token until you unset it")
    previous, previous_layer = _previous_token(inv, settings, role)
    if previous is not None and not force and not token_stdin:
        reused = _check_reuse(inv, settings, previous, previous_layer, role)
        if reused is not None:
            return reused
    if token_stdin:
        return _login_with_token(inv, settings, user, role, choice, previous, previous_layer)
    return _login_with_password(inv, settings, user, role, choice, previous, previous_layer)


@click.command("login")
@click.option("--user", "user_name", metavar="NAME",
              help="EDH user name (default: PAI_EDH_USER, edh.user, the last login, else asked).")
@click.option("--role", type=click.Choice(ROLES), default="user", show_default=True,
              help="Token scope: user (desktops, Batch, sharing) or operator (EDH admins: users and desktop "
                   "stacks; 8 hours, not renewable).")
@click.option("--store", "store_choice", type=click.Choice(STORES), default="auto", show_default=True,
              help="Where the token is kept. auto: AWS Secrets Manager when AWS credentials are available, else "
                   "the OS keychain, else an owner-only file (operator tokens: keychain, else file).")
@click.option("--token-stdin", is_flag=True, default=False,
              help="Read a token created on the portal page My API Tokens from stdin instead of using a password "
                   "(SSO or MFA clusters).")
@click.option("--force", is_flag=True, default=False, help="Replace a stored token that is still valid.")
@click.option("--endpoint", metavar="URL", default=None,
              help="EDH portal URL (https://host), from your team's settings or sign-in instructions; remembered "
                   "for later commands.")
@click.option("--cluster-id", "cluster_id", metavar="ID", default=None,
              help="EDH cluster id, from your team's settings or sign-in instructions; remembered for later "
                   "commands.")
@click.option("--tls-pin", metavar="SHA256", default=None,
              help="SHA-256 of the portal certificate while the portal uses EDH's default certificate; "
                   "remembered for later commands.")
@json_option
@click.pass_context
def login_cmd(ctx, user_name, role, store_choice, token_stdin, force, endpoint, cluster_id, tls_pin, as_json):
    """Sign in to EDH once; every later `pai edh` command uses the stored token.

    \b
    pai edh login --user alice --endpoint https://edh.example.com --cluster-id edh-team1
    pai edh login                               # again later: user, portal and cluster are remembered
    pai edh login --user alice --token-stdin    # paste a token created in the portal (SSO, MFA)
    pai edh login --user admin --role operator  # an EDH admin's 8-hour operator token
    """
    inv = Invocation(ctx, "login", as_json, remembered=False)  # _login_settings applies the memory itself
    inv.run(lambda: _login(inv, user_name, role, store_choice, token_stdin, force, endpoint, cluster_id, tls_pin))


# ---------------------------------------------------------------------------------------------------------
# whoami, logout
# ---------------------------------------------------------------------------------------------------------

def _logged_in(inv, role="user"):
    settings = inv.settings()
    store = inv.store(settings, role=role)
    record = store.get()  # EdhNotLoggedIn (exit 3) when no store holds a token
    inv.absorb(store)
    return settings, store, record


def _whoami(inv, role="user"):
    settings, store, record = _logged_in(inv, role)
    tokens = inv.client(settings, store).request("GET", "/api/user/tokens")
    record = store.find() or record
    inv.absorb(store)
    entry = find_token(tokens, record)
    if entry is None:
        raise Failure(EXIT_AUTH, "EDH no longer lists this token as active", hint="Run `pai edh login`.")
    view = token_view(entry, current=True)
    view["hours_left"] = hours_left(entry.get("expires_at"))
    data = {"user": record.user, "cluster_id": settings.cluster_id or record.cluster_id,
            "endpoint": settings.endpoint or record.endpoint, "store": store.source, "role": role, "api_token": view}
    left = f" ({view['hours_left']:.0f} h left)" if view["hours_left"] is not None else ""
    renewals = (f"{view['renewal_count']} of {view['max_renewals']}" if view["renewable"] else "not renewable")
    lines = [
        f"user      {record.user}",
        f"cluster   {data['cluster_id']}",
        f"portal    {data['endpoint']}",
        f"token     {view['hint']} (id {view['id']}, scope {view['scope']})",
        f"expires   {when(entry.get('expires_at'))}{left}",
        f"renewals  {renewals}",
        f"stored in {where_stored(store.source, store)}",
    ]
    return data, lines


@click.command("whoami")
@click.option("--role", type=click.Choice(ROLES), default="user", show_default=True,
              help="Which login: the regular token, or an EDH admin's operator token.")
@json_option
@click.pass_context
def whoami_cmd(ctx, role, as_json):
    """Show the EDH user, cluster and token (hint and expiry only) that pai uses."""
    inv = Invocation(ctx, "whoami", as_json)
    inv.run(lambda: _whoami(inv, role))


def _logout(inv, yes, local_only, role="user"):
    from pai.edh.client import EdhAuthError, EdhError, EdhNotFound, EdhValidationError

    settings = inv.settings()
    store = inv.store(settings, role=role)
    record = store.find()
    inv.absorb(store)
    if record is None:
        lines = ["Not logged in to EDH; nothing to do."]
        other = "operator" if role == "user" else "user"
        try:
            if inv.store(settings, layers=("keychain", "file"), role=other).find() is not None:
                lines.append(f"This computer keeps a token of the {other} role: pai edh logout --role {other}")
        except Exception:  # noqa: BLE001 - only a hint
            pass
        return {"logged_in": False, "revoked": [], "removed_from": []}, lines
    source = store.source
    action = "stop using" if source == "env" else "delete it from"
    inv.confirm(f"Revoke EDH token {record.hint} of {record.user} and {action} {where_stored(source, store)}?", yes)
    revoked = []
    if local_only:
        inv.warn(f"the token was not revoked: it stays valid until {when(record.expires_at)} unless you revoke "
                 "it on the portal page My API Tokens")
    else:
        client = inv.client(settings, MemoryStore(record))
        try:
            token_id = record.token_id
            if token_id is None:
                entry = find_token(client.request("GET", "/api/user/tokens"), record)
                token_id = entry.get("id") if entry else None
            if token_id is None:
                inv.warn("EDH does not list this token as active any more")
            else:
                client.request("DELETE", f"/api/user/tokens/{token_id}")
                revoked.append(token_id)
        except EdhAuthError:
            inv.warn("EDH no longer accepts this token (it expired or was revoked)")
        except (EdhNotFound, EdhValidationError):
            inv.warn("EDH reports the token as already revoked")
        except EdhError as exc:
            if getattr(exc, "status", None):
                raise
            raise Failure(getattr(exc, "exit_code", EXIT_TRANSPORT), f"cannot reach EDH to revoke the token: "
                                                                     f"{edh_text(exc)}",
                          hint="The stored token was kept. Retry later, or use --local-only to delete it "
                               "without revoking it.")
    removed = []
    if source == "env":
        inv.warn(f"the token comes from {ENV_TOKEN}: unset the variable (pai never stores environment tokens)")
    else:
        removed = store.delete()
        inv.absorb(store)
    data = {"logged_in": False, "user": record.user, "revoked": revoked, "removed_from": removed}
    done = f"Logged out {record.user}" + (f": token {record.hint} revoked" if revoked else "")
    if removed:
        done += ", removed from " + ", ".join(STORE_LABELS.get(r, r) for r in removed)
    return data, [done + "."]


@click.command("logout")
@click.option("--local-only", is_flag=True, default=False,
              help="Delete the stored token without revoking it (when EDH is unreachable).")
@click.option("--role", type=click.Choice(ROLES), default="user", show_default=True,
              help="Which login: the regular token, or an EDH admin's operator token.")
@yes_option
@json_option
@click.pass_context
def logout_cmd(ctx, local_only, role, yes, as_json):
    """Revoke the stored EDH token and delete it from the token store."""
    inv = Invocation(ctx, "logout", as_json)
    inv.run(lambda: _logout(inv, yes, local_only, role))


# ---------------------------------------------------------------------------------------------------------
# token list, renew, scope
# ---------------------------------------------------------------------------------------------------------

def table(headers, rows) -> list:
    widths = [max([len(str(h))] + [len(str(r[i])) for r in rows]) for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    return [fmt.format(*headers).rstrip()] + [fmt.format(*(str(c) for c in row)).rstrip() for row in rows]


def _token_list(inv, role="user"):
    settings, store, record = _logged_in(inv, role)
    tokens = inv.client(settings, store).request("GET", "/api/user/tokens")
    record = store.find() or record
    inv.absorb(store)
    current = find_token(tokens, record)
    views = [token_view(t, current=t is current) for t in (tokens or []) if isinstance(t, dict)]
    rows = [(("* " if v["current"] else "  ") + str(v["id"]), v["name"], v["hint"], when(v["expires_at"]),
             f"{v['renewal_count']}/{v['max_renewals']}" if v["renewable"] else "no",
             v["last_used_at"] or "-", v["scope"]) for v in views]
    lines = table(("  ID", "NAME", "HINT", "EXPIRES", "RENEWALS", "LAST USED", "SCOPE"), rows)
    lines.append("* = the token pai uses on this machine")
    return {"user": record.user, "api_tokens": views}, lines


def _renewal_hours(client, record) -> int:
    """How far EDH extends a token on renewal: its policy's default lifetime, capped by the maximum."""
    from pai.edh.client import EdhError

    try:
        policy = client.request("GET", "/api/user/tokens/policy")
        default = int(policy.get("default_lifetime_hours", DEFAULT_RENEWAL_HOURS))
        return max(1, min(default, int(policy.get("max_lifetime_hours", default))))
    except (EdhError, AttributeError, TypeError, ValueError):
        return record.renewal_hours or DEFAULT_RENEWAL_HOURS


def _token_renew(inv, role="user"):
    from pai.edh.credentials import parse_time

    settings, store, record = _logged_in(inv, role)
    if store.source == "env":
        raise Failure(EXIT_USAGE, f"tokens from {ENV_TOKEN} are renewed by whoever issued them")
    client = inv.client(settings, MemoryStore(record))  # explicit renewal only, no automatic one first
    entry = find_token(client.request("GET", "/api/user/tokens"), record)
    if entry is None:
        raise Failure(EXIT_AUTH, "EDH no longer lists this token as active", hint="Run `pai edh login`.")
    if not entry.get("renewable"):
        raise Failure(EXIT_AUTH, "this token is not renewable",
                      hint="Run `pai edh login` for a new one (operator tokens last 8 hours).")
    extension = _renewal_hours(client, record)
    left = hours_left(entry.get("expires_at"))
    data = {"token_id": entry.get("id"), "hint": entry.get("hint"), "renewal_hours": extension}
    if left is not None and left >= extension:
        data.update({"renewed": False, "expires_at": entry.get("expires_at")})
        return data, [f"No renewal needed: token {entry.get('hint')} is valid until {when(entry.get('expires_at'))} "
                      f"({left:.0f} h left). EDH renews a token to {extension} h from now, so pai renews it once "
                      "less than that remains."]
    message = client.request("POST", f"/api/user/tokens/{entry.get('id')}/renew")
    expires = message.get("expires_at") if isinstance(message, dict) else None
    record.token_id = entry.get("id")
    record.expires_at = parse_time(expires) if expires else record.expires_at
    record.renewal_hours = extension
    record.renewable = True
    store.save(record)
    inv.absorb(store)
    data.update({"renewed": True, "expires_at": expires,
                 "renewal_count": message.get("renewal_count") if isinstance(message, dict) else None})
    return data, [f"Renewed token {entry.get('hint')}: valid until {when(expires)}."]


@click.group("token")
def token_group():
    """Your EDH API tokens: list, renew, and the scope documents pai uses."""


@token_group.command("list")
@click.option("--role", type=click.Choice(ROLES), default="user", show_default=True,
              help="Which login: the regular token, or an EDH admin's operator token.")
@json_option
@click.pass_context
def token_list_cmd(ctx, role, as_json):
    """List your active EDH API tokens (hints only; the one pai uses is marked)."""
    inv = Invocation(ctx, "token.list", as_json)
    inv.run(lambda: _token_list(inv, role))


@token_group.command("renew")
@click.option("--role", type=click.Choice(ROLES), default="user", show_default=True,
              help="Which login: the regular token, or an EDH admin's operator token.")
@json_option
@click.pass_context
def token_renew_cmd(ctx, role, as_json):
    """Renew the stored token now when that extends it (pai also renews automatically)."""
    inv = Invocation(ctx, "token.renew", as_json)
    inv.run(lambda: _token_renew(inv, role))


@token_group.command("scope")
@click.option("--role", type=click.Choice(ROLES), default="user", show_default=True)
@json_option
@click.pass_context
def token_scope_cmd(ctx, role, as_json):
    """Print a role's scope document, to paste as the custom scope on the portal page My API Tokens.

    Text mode prints the document alone (ready to paste); with --json it is `data.scope` of the envelope.
    """
    document = load_scope(role)
    inv = Invocation(ctx, "token.scope", as_json)
    if inv.json:
        inv.run(lambda: ({"role": role, "scope": document}, []))
        return
    click.echo(json.dumps(document, indent=2))


def register(group: click.Group) -> None:
    """Add login, whoami, logout and token to the `pai edh` group."""
    for command in (login_cmd, whoami_cmd, logout_cmd, token_group):
        group.add_command(command)
