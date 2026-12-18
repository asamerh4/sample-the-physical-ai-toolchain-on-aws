"""HTTPS client for the EDH REST API (standard library only).

Every call goes to the configured origin only (``https://host[:port]``), over a TLS connection that
``pai.edh.tls`` verifies before any byte of the request is sent. Calls authenticate with an EDH scoped token
(user and token headers); the owner of every desktop or job is the token's user, so the client refuses
fields that would name another owner (``on_behalf_of``).

EDH answers ``{"success": bool, "message": ...}``. ``EdhClient.request`` returns ``message`` when the status
is 2xx and ``success`` is true, and raises otherwise:

==============================  ====================================================  ====
Exception                       EDH answer                                            Exit
==============================  ====================================================  ====
``EdhAuthError``                401, 403; 400 "Feature not available"                 3
``EdhNotFound``                 404 JSON (not found or not owned) / plain-text 404    4 / 5
``EdhValidationError``          other 400 (2); a 500 whose message is a validation    2 / 5
``EdhConflict``                 409; a 500 that refuses the desktop's current state   8 (3 for the token limit)
``EdhCapacityError``            "insufficient capacity" messages (usually HTTP 500)   5
``EdhServerError``              other 5xx                                             5
``EdhProtocolError``            redirect, non-JSON answer, ``success: false`` on 2xx  5
``EdhTimeoutError``             no answer in time                                     6
``EdhTransportError``           DNS, connect or TLS verification failure              7
==============================  ====================================================  ====

EDH appends ``(Request ID: <uuid>)`` to error messages; it is kept in ``EdhError.request_id``. Messages and
bodies are redacted. GET requests are retried on connection errors, read timeouts and 502/503/504; writes
are never retried (EDH has no idempotency key). Redirects are never followed. Debug logging (logger
``pai.edh``) records method, path, status, duration and request id, never headers or bodies.
"""

from __future__ import annotations

import base64
import http.client
import json as _json
import logging
import random
import re
import socket
import ssl
import time
import urllib.parse
import urllib.request
from dataclasses import replace
from typing import Any, Mapping

from pai import __version__
from pai.edh import tls as _tls
from pai.edh.config import USER_RE, EdhConfigError, validate_endpoint
from pai.edh.credentials import TokenStore, redact, redact_obj, register_secret

log = logging.getLogger("pai.edh")

HEADER_USER = "X-Edh-User"
HEADER_TOKEN = "X-Edh-Token"
HEADER_PASSWORD = "X-Edh-Password"
AUTHENTICATE_PATH = "/api/user/tokens/authenticate"
DEFAULT_TIMEOUT = 30
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_TEXT_BYTES = 16 * 1024
GET_ATTEMPTS = 3
BACKOFF_SECONDS = (1, 2, 4)
RETRY_STATUSES = (502, 503, 504)
# Query parameters EDH needs; a missing or other value fails there (list requires is_active=true|false).
REQUIRED_QUERY = {"/api/dcv/virtual_desktops/list": {"is_active": ("true", "false")}}
FORBIDDEN_FIELDS = frozenset({"on_behalf_of"})
FORBIDDEN_BY_PATH = {"/api/dcv/virtual_desktops/connection_file": frozenset({"owner"})}

_REQUEST_ID_RE = re.compile(r"Request ID:\s*([0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})")
_FEATURE_RE = re.compile(r"Feature not available", re.I)
_CAPACITY_RE = re.compile(
    r"InsufficientInstanceCapacity|ReservationCapacityExceeded|InsufficientCapacity|insufficient capacity|"
    r"capacity[^.]{0,80}\binsufficient\b|do(?:es)? not have (?:sufficient|enough)[^.]{0,80}capacity|"
    r"not (?:have )?enough available instance capacity|unable to find available capacity|"
    r"no reserved capacity available|greater than available capacity", re.I)
_CONFLICT_RE = re.compile(
    r"already running|already stopped|not yet stopped|is not stopped|not currently in a stopped state|"
    r"only modify a stopped desktop|still being started|no running instance to stop|IncorrectInstanceState|"
    r"max number of .{0,60}already reached|already exists", re.I)
_VALIDATION_RE = re.compile(
    r"parameter is missing|\bis missing\b|must be|must not|cannot be|can not be|is not allowed|not allowed by|"
    r"is not valid|not a valid|does not seem|\binvalid\b|is required|you must specify|does not exist|"
    r"\bnot found\b|unable to find|unable to validate|unable to resolve the availability zone|"
    r"no private subnet is available|does not support|limited dcv to|\bsorry\b|unable to parse", re.I)


# ----------------------------------------------------------------------------------------------- errors

class EdhError(Exception):
    """An EDH call failed. ``status`` is the HTTP status (None when no answer arrived)."""

    exit_code = 5

    def __init__(self, status: int | None, message: Any, request_id: str | None = None, body: Any = None):
        self.status = status
        self.message = redact(message if message is not None else "")
        self.request_id = request_id or request_id_of(self.message)
        self.body = redact_obj(body) if body is not None else None
        super().__init__(self.message)

    def __str__(self) -> str:
        return f"HTTP {self.status}: {self.message}" if self.status else self.message


class EdhTransportError(EdhError):
    """DNS, connection or TLS failure; nothing was received from EDH."""

    exit_code = 7

    def __init__(self, status, message, request_id=None, body=None, *, tls: bool = False, retryable: bool = True):
        super().__init__(status, message, request_id, body)
        self.tls = tls
        self.retryable = retryable and not tls


class EdhTimeoutError(EdhError):
    exit_code = 6


class EdhAuthError(EdhError):
    """401 or 403: not logged in, token expired, revoked or out of scope, renewal refused."""

    exit_code = 3


class EdhNotLoggedIn(EdhAuthError):
    """No token in any store."""


class EdhFeatureUnavailable(EdhAuthError):
    """EDH's feature flag denies the feature to this user (HTTP 400 "Feature not available")."""


class EdhNotFound(EdhError):
    """404. ``unknown_path`` is True for EDH's plain-text 404, which means the API path does not exist."""

    def __init__(self, status, message, request_id=None, body=None, *, unknown_path: bool = False):
        super().__init__(status, message, request_id, body)
        self.unknown_path = unknown_path

    @property
    def exit_code(self) -> int:
        return 5 if self.unknown_path else 4


class EdhValidationError(EdhError):
    """EDH refused the input: HTTP 400, or one of EDH's validation errors that arrive as HTTP 500."""

    @property
    def exit_code(self) -> int:
        return 5 if (self.status or 0) >= 500 else 2


class EdhConflict(EdhValidationError):
    """The current state forbids the call (already running, not stopped, limits); 409 token limit."""

    @property
    def token_limit(self) -> bool:
        return isinstance(self.body, dict) and "existing_tokens" in self.body

    @property
    def exit_code(self) -> int:
        return 3 if self.token_limit else 8


class EdhServerError(EdhError):
    exit_code = 5


class EdhCapacityError(EdhServerError):
    """AWS had no capacity for the instance type (start, create, reserved seats)."""


class EdhProtocolError(EdhError):
    """Unexpected answer: a redirect, HTML or text where JSON was expected, ``success: false`` with 2xx."""

    exit_code = 5


def request_id_of(text: Any) -> str | None:
    match = _REQUEST_ID_RE.search(str(text or ""))
    return match.group(1) if match else None


def is_capacity_error(text: Any) -> bool:
    """True when an EDH or AWS message reports missing EC2 capacity."""
    return bool(_CAPACITY_RE.search(str(text or "")))


def error_from_response(status: int, body: Any, is_json: bool = True) -> EdhError:
    """Map an EDH error answer to the matching exception (see the module table)."""
    message = body.get("message") if isinstance(body, dict) else None
    if not isinstance(message, (str, type(None))):
        message = _json.dumps(message, default=str)
    handled = isinstance(body, dict) and "success" in body
    if status == 401:
        return EdhAuthError(status, (message or "Not authorized") + ": the token is missing, expired, revoked or "
                            "not allowed to make this call; run `pai edh login`", body=body)
    if status == 403:
        return EdhAuthError(status, message or "Forbidden", body=body)
    if status == 404:
        if not is_json:
            return EdhNotFound(status, "EDH does not know this API path (is the EDH version supported?)",
                               unknown_path=True)
        return EdhNotFound(status, message or "Not found", body=body)
    if status == 409:
        return EdhConflict(status, message or "Conflict", body=body)
    text = message or ""
    if 400 <= status < 500:
        if _FEATURE_RE.search(text):
            return EdhFeatureUnavailable(status, text, body=body)
        if is_capacity_error(text):
            return EdhCapacityError(status, text, body=body)
        if _CONFLICT_RE.search(text):
            return EdhConflict(status, text, body=body)
        if status == 429:
            return EdhServerError(status, text or "Too many requests", body=body)
        return EdhValidationError(status, text or f"HTTP {status}", body=body)
    if status >= 500:
        if not is_json or message is None:
            return EdhServerError(status, message or f"HTTP {status} from the EDH endpoint or its load balancer",
                                  body=body if is_json else None)
        if is_capacity_error(text):
            return EdhCapacityError(status, text, body=body)
        if handled and _CONFLICT_RE.search(text):
            return EdhConflict(status, text, body=body)
        if handled and _VALIDATION_RE.search(text):
            return EdhValidationError(status, text, body=body)
        return EdhServerError(status, text, body=body)
    return EdhProtocolError(status, text or f"unexpected HTTP {status}", body=body)


# ----------------------------------------------------------------------------------------------- transport

def _proxy_for(host: str):
    """(host, port, headers) of the HTTPS proxy to tunnel through, or None (HTTPS_PROXY / NO_PROXY)."""
    if host in ("localhost", "127.0.0.1", "::1"):
        return None
    proxy = urllib.request.getproxies().get("https")
    if not proxy or urllib.request.proxy_bypass(host):
        return None
    parts = urllib.parse.urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    if parts.scheme != "http" or not parts.hostname:
        raise EdhConfigError("HTTPS_PROXY must be an http:// proxy (the EDH connection is tunnelled through it)")
    headers = {}
    if parts.username:
        raw = f"{urllib.parse.unquote(parts.username)}:{urllib.parse.unquote(parts.password or '')}"
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(raw.encode()).decode()
    return parts.hostname, parts.port or 8080, headers


class _Connection(http.client.HTTPSConnection):
    """HTTPS connection that re-checks the certificate pin after connecting and keeps the fingerprint."""

    def __init__(self, *args, edh_settings=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._edh_settings = edh_settings
        self.peer_sha256 = None

    def connect(self):
        super().connect()
        self.peer_sha256 = _tls.check_peer(self.sock, self._edh_settings)


class HttpsTransport:
    """One verified HTTPS connection per request to the configured EDH origin."""

    def __init__(self, settings):
        self.settings = settings
        self.base_url = validate_endpoint(settings.endpoint)
        parts = urllib.parse.urlsplit(self.base_url)
        self.host = parts.hostname
        self.port = parts.port or 443
        self.context = _tls.ssl_context(settings)
        self.peer_sha256 = None

    def _connection(self, timeout: float) -> _Connection:
        proxy = _proxy_for(self.host)
        if proxy:
            conn = _Connection(proxy[0], proxy[1], timeout=timeout, context=self.context,
                               edh_settings=self.settings)
            conn.set_tunnel(self.host, self.port, headers=proxy[2] or None)
            return conn
        return _Connection(self.host, self.port, timeout=timeout, context=self.context, edh_settings=self.settings)

    def send(self, method: str, target: str, headers: Mapping, body: bytes | None, timeout: float,
             max_bytes: int = MAX_RESPONSE_BYTES):
        where = f"{self.host}:{self.port}"
        conn = self._connection(timeout)
        phase = "connect"
        try:
            conn.connect()
            self.peer_sha256 = conn.peer_sha256
            phase = "request"
            conn.request(method, target, body=body, headers=dict(headers))
            response = conn.getresponse()
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise EdhProtocolError(response.status, f"the EDH answer is larger than {max_bytes} bytes")
            return response.status, response.headers, data
        except _tls.TlsPinError as exc:
            raise EdhTransportError(None, f"TLS verification of {where} failed: {exc}", tls=True) from None
        except ssl.SSLCertVerificationError as exc:
            reason = getattr(exc, "verify_message", None) or str(exc)
            raise EdhTransportError(None, f"TLS verification of {where} failed: {reason}. "
                                    f"{_tls.verify_hint(self.settings)}", tls=True) from None
        except ssl.SSLError as exc:
            raise EdhTransportError(None, f"TLS handshake with {where} failed: {exc.reason or exc}",
                                    tls=True) from None
        except (socket.timeout, TimeoutError):
            if phase == "connect":
                raise EdhTransportError(None, f"connecting to {where} timed out: check the URL, the VPN, and that "
                                        "an EDH administrator allows your network") from None
            raise EdhTimeoutError(None, f"EDH did not answer within {timeout:g} s") from None
        except socket.gaierror:
            raise EdhTransportError(None, f"cannot resolve {self.host}: check edh.endpoint") from None
        except (OSError, http.client.HTTPException) as exc:
            raise EdhTransportError(None, f"connection to {where} failed ({type(exc).__name__})") from None
        finally:
            conn.close()


# ----------------------------------------------------------------------------------------------- client

def _param(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple, set)):
        return ",".join(str(v) for v in value)
    return str(value)


def _form_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return _json.dumps(value, separators=(",", ":"))
    return str(value)


def _content_type(headers) -> str:
    return str((headers.get("Content-Type") if headers is not None else "") or "").split(";")[0].strip().lower()


class EdhClient:
    """EDH REST client for one cluster and user.

    ``store`` defaults to ``TokenStore(settings)``. Before the first authenticated call the token is renewed
    if it is close to expiry (``auto_renew``). ``transport`` replaces the HTTPS transport (tests).
    """

    def __init__(self, settings, store=None, *, transport=None, auto_renew: bool = True,
                 timeout: float = DEFAULT_TIMEOUT, sleep=time.sleep):
        self.settings = settings
        self.store = store if store is not None else TokenStore(settings)
        self._transport = transport
        self._auto_renew = auto_renew
        self._renew_checked = False
        self._record = None
        self.timeout = timeout
        self._sleep = sleep
        self.user_agent = f"pai-cli/{__version__} (edh)"
        self.last_request_id = None

    # -- context --------------------------------------------------------------------------------------

    @property
    def peer_sha256(self) -> str | None:
        """SHA-256 of the certificate seen on the last connection."""
        return getattr(self._transport, "peer_sha256", None)

    @property
    def user(self) -> str | None:
        return self._record.user if self._record else self.settings.user

    def _token(self):
        if self._record is None:
            self._record = self.store.get()
        if self._auto_renew and not self._renew_checked:
            self._renew_checked = True
            try:
                self.store.renew_if_needed(self)
            except EdhAuthError:
                raise
            except EdhError as exc:
                self.store.warnings.append(f"token renewal skipped: {exc}")
        return self._record

    def origin_settings(self, record=None):
        """The settings of the EDH origin this client talks to: the configured endpoint and pin, else those
        remembered with a stored token (never those of an environment token, which carries none)."""
        record = record if record is not None else self._record
        stored = record is not None and self.store.source not in ("env", "none")
        endpoint = self.settings.endpoint or (record.endpoint if stored else None)
        if not endpoint:
            raise EdhConfigError("no EDH endpoint: set edh.endpoint or PAI_EDH_ENDPOINT (https://<portal host>)")
        pin = self.settings.tls_pin_sha256 or (record.tls_pin_sha256 if stored else None)
        return replace(self.settings, endpoint=endpoint, tls_pin_sha256=pin)

    def _transport_for(self, record):
        if self._transport is not None:
            return self._transport
        self._transport = HttpsTransport(self.origin_settings(record))
        return self._transport

    def _headers(self, accept: str = "application/json") -> dict:
        return {"Accept": accept, "Accept-Language": "en", "User-Agent": self.user_agent}

    @staticmethod
    def _check_fields(path: str, *fields: Mapping | None) -> None:
        forbidden = FORBIDDEN_FIELDS | FORBIDDEN_BY_PATH.get(path, frozenset())
        for mapping in fields:
            if isinstance(mapping, Mapping):
                bad = forbidden.intersection(mapping)
                if bad:
                    raise ValueError(f"refusing to send {', '.join(sorted(bad))}: EDH takes the owner from the "
                                     "authenticated token")

    @staticmethod
    def _target(path: str, params: Mapping | None) -> str:
        if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "://" in path
                or any(c in path for c in "?#\r\n\t ")):
            raise ValueError(f"invalid EDH API path {path!r}: pass a path such as /api/user/tokens and use params")
        params = {k: v for k, v in (params or {}).items() if v is not None}
        for name, allowed in REQUIRED_QUERY.get(path, {}).items():
            if _param(params.get(name, "")) not in allowed:
                raise ValueError(f"{path} needs {name}={' or '.join(allowed)}")
        if not params:
            return path
        return f"{path}?{urllib.parse.urlencode([(k, _param(v)) for k, v in params.items()])}"

    # -- calls ----------------------------------------------------------------------------------------

    def _send(self, transport, method, target, path, headers, body, timeout, retry, max_bytes):
        attempts = GET_ATTEMPTS if retry else 1
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            try:
                status, rheaders, raw = transport.send(method, target, headers, body, timeout, max_bytes)
            except (EdhTransportError, EdhTimeoutError) as exc:
                log.debug("edh %s %s failed after %d ms: %s", method, path,
                          (time.monotonic() - started) * 1000, exc.message)
                if attempt == attempts or not getattr(exc, "retryable", True):
                    raise
            else:
                log.debug("edh %s %s -> %s (%d ms)", method, path, status, (time.monotonic() - started) * 1000)
                if status not in RETRY_STATUSES or attempt == attempts:
                    return status, rheaders, raw
            self._sleep(BACKOFF_SECONDS[attempt - 1] + random.uniform(0, 0.25))
        raise AssertionError("unreachable")

    def _parse(self, status, rheaders, raw, method, path):
        ctype = _content_type(rheaders)
        is_json = ctype == "application/json" or ctype.endswith("+json")
        body = None
        if is_json and raw and raw.strip():
            try:
                body = _json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise EdhProtocolError(status, "EDH returned invalid JSON") from None
        if 300 <= status < 400:
            raise EdhProtocolError(status, "EDH answered with a redirect: edh.endpoint must be the portal base URL "
                                   "(https://host), not a page or a proxy")
        if 200 <= status < 300:
            if not is_json:
                raise EdhProtocolError(status, f"expected JSON from EDH, got {ctype or 'no content type'} "
                                       "(a login page or a proxy?)")
            if isinstance(body, dict) and "success" in body:
                if body.get("success") is True:
                    return body.get("message")
                raise EdhProtocolError(status, body.get("message") or "EDH reported a failure", body=body)
            return body
        error = error_from_response(status, body, is_json)
        self.last_request_id = error.request_id
        log.debug("edh %s %s error %s request id %s", method, path, status, error.request_id)
        raise error

    def request(self, method: str, path: str, params: Mapping | None = None, json: Any = None,
                form: Mapping | None = None, *, timeout: float | None = None, auth: bool = True) -> Any:
        """Call EDH and return its ``message`` (usually a dict; some endpoints return a list or a sentence).

        ``params`` go into the query string, ``form`` is sent urlencoded (also for DELETE; dict and list values
        become JSON strings, booleans true/false), ``json`` as a JSON body.
        """
        method = method.upper()
        if json is not None and form is not None:
            raise ValueError("pass json or form, not both")
        self._check_fields(path, params, form, json if isinstance(json, Mapping) else None)
        target = self._target(path, params)
        headers = self._headers()
        body = None
        if form is not None:
            body = urllib.parse.urlencode([(k, _form_value(v)) for k, v in form.items() if v is not None]).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json is not None:
            body = _json.dumps(json).encode("utf-8")
            headers["Content-Type"] = "application/json"
        record = None
        if auth:
            record = self._token()
            headers[HEADER_USER] = record.user
            headers[HEADER_TOKEN] = record.token
        transport = self._transport_for(record)
        status, rheaders, raw = self._send(transport, method, target, path, headers, body,
                                           timeout or self.timeout, method == "GET", MAX_RESPONSE_BYTES)
        return self._parse(status, rheaders, raw, method, path)

    def request_text(self, method: str, path: str, params: Mapping | None = None, *,
                     max_bytes: int = MAX_TEXT_BYTES, timeout: float | None = None) -> str:
        """Call an endpoint that answers with text (the ``.dcv`` connection file). Errors as for ``request``."""
        method = method.upper()
        self._check_fields(path, params)
        target = self._target(path, params)
        headers = self._headers("text/plain, application/json")
        record = self._token()
        headers[HEADER_USER] = record.user
        headers[HEADER_TOKEN] = record.token
        transport = self._transport_for(record)
        status, rheaders, raw = self._send(transport, method, target, path, headers, None,
                                           timeout or self.timeout, method == "GET", max_bytes)
        if 200 <= status < 300 and _content_type(rheaders).startswith("text/"):
            return raw.decode("utf-8", errors="replace")
        self._parse(status, rheaders, raw, method, path)  # raises for every error answer
        raise EdhProtocolError(status, "expected a text answer from EDH")

    def password_login(self, user: str, password: str, payload: Mapping, *, timeout: float | None = None) -> dict:
        """Exchange a directory password for a scoped token (``POST /api/user/tokens/authenticate``).

        ``payload`` carries ``name``, ``permissions`` (the scope document) and an explicit ``lifetime_hours``.
        The password travels only in a request header on the verified connection; it is never retried, logged
        or stored. Returns EDH's message (``id``, ``token``, ``hint``, ``expires_at``, ...).
        """
        if not isinstance(user, str) or not USER_RE.match(user):
            raise EdhConfigError(f"invalid EDH user name {user!r}")
        if not password:
            raise ValueError("the password is empty")
        missing = {"name", "permissions", "lifetime_hours"} - set(payload or {})
        if missing:
            raise ValueError(f"the token request needs {', '.join(sorted(missing))} (lifetime_hours is always explicit)")
        register_secret(password)
        headers = self._headers()
        headers.update({HEADER_USER: user, HEADER_PASSWORD: password, "Content-Type": "application/json"})
        transport = self._transport_for(None)
        body = _json.dumps(dict(payload)).encode("utf-8")
        status, rheaders, raw = self._send(transport, "POST", AUTHENTICATE_PATH, AUTHENTICATE_PATH, headers, body,
                                           timeout or self.timeout, False, MAX_RESPONSE_BYTES)
        try:
            message = self._parse(status, rheaders, raw, "POST", AUTHENTICATE_PATH)
        except EdhAuthError as exc:
            if exc.status == 401:
                exc.message = ("EDH did not accept the user name and password. If they are right, the account may "
                               "be outside the directory groups allowed to sign in; ask an EDH administrator.")
                exc.args = (exc.message,)
            raise
        if isinstance(message, dict) and message.get("token"):
            register_secret(message["token"])
        return message

    # -- token helpers --------------------------------------------------------------------------------

    def list_tokens(self) -> list:
        """The user's active tokens (metadata and hints; EDH never returns token values here)."""
        return self.request("GET", "/api/user/tokens") or []

    def renew_token(self, token_id: int) -> dict:
        return self.request("POST", f"/api/user/tokens/{int(token_id)}/renew")

    def revoke_token(self, token_id: int) -> Any:
        return self.request("DELETE", f"/api/user/tokens/{int(token_id)}")
