"""EDH API tokens: layered storage, automatic renewal and redaction.

A token is looked up in this order; the first layer that holds one wins (``TokenStore.source`` names it):

1. ``env``: ``PAI_EDH_TOKEN`` with ``PAI_EDH_USER`` (CI and automation). Never written, never renewed here.
2. ``secretsmanager``: AWS Secrets Manager secret ``physical-ai/edh/<cluster_id>/<user>`` (or
   ``edh.tokenSecretId``), read and written with SigV4 through the default credential chain. This is the
   primary store, shared by the user's machines. A new secret is encrypted with the AWS managed key, or with
   ``edh.tokenSecretKmsKeyId`` when the team's policy requires a customer managed key. The layer is skipped
   when the AWS credentials come from a shared machine role (instance or container role) unless
   ``edh.tokenSecretId`` names the secret explicitly.
3. ``keychain``: the OS keychain (macOS ``security``, Linux ``secret-tool``), called with ``subprocess``; the
   token never appears in a process argument list.
4. ``file``: ``~/.config/pai/edh/<cluster_id>.json`` with mode 0600 in a 0700 directory (``PAI_EDH_STATE_DIR``
   or ``XDG_CONFIG_HOME`` move it). Files or directories that other users can read are refused.

The state file in layer 4 also remembers the user name, endpoint and token metadata when the token itself
lives in Secrets Manager or the keychain, so after ``pai edh login`` no other setting is needed
(``remembered_login`` reads it for ``pai.edh.config.load_settings``). When the state file records that the
token lives in the keychain or the file, a Secrets Manager layer that cannot be read is skipped without a
warning: the lookup order stays the same, only the noise goes.

Secret JSON (also the keychain payload): ``cluster_id``, ``endpoint``, ``user``, ``token``, ``token_id``,
``expires_at``, ``tls_cert_sha256``, ``tls_cert_acm_arn``, plus ``token_name``, ``renewable`` and
``renewal_hours`` when known. Passwords are never stored.

Renewal: ``POST /api/user/tokens/<id>/renew`` once less than ``renew_threshold(extension)`` remains: 72 h, or
three quarters of the renewal length when that is shorter. EDH sets the new expiry to now plus its policy's
default lifetime (24 h unless an EDH administrator changed it), so with the 72 h rule alone every command would renew a
24 h token again and spend EDH's renewal budget (``max_renewals``) about once an hour. The three-quarter cap
means every renewal gains at least a quarter of the renewal length (6 h of a 24 h policy), and the last command
of a workday still carries the token past the next morning. The CLI never shortens a token, and it learns the
renewal length from EDH's answer.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from pai.edh.config import CLUSTER_ID_RE, SECRET_ID_PREFIX, USER_RE, EdhConfigError

LAYERS = ("env", "secretsmanager", "keychain", "file")
WRITABLE_LAYERS = ("secretsmanager", "keychain", "file")
# Tokens of the two login roles are kept apart: the operator token of an EDH admin (`pai edh login --role
# operator`) has its own state file and keychain entry, never goes to Secrets Manager, and never replaces the same
# person's regular (user) token, which their other computers may share.
STORE_ROLES = ("user", "operator")
_ROLE_STATE_SUFFIX = {"user": "", "operator": ".operator"}
_ROLE_KEYCHAIN_SUFFIX = {"user": "", "operator": "#operator"}
RENEW_WITHIN_HOURS = 72
DEFAULT_RENEWAL_HOURS = 24
RENEW_SHARE = 0.75  # renew once less than this share of the renewal length remains (each renewal gains 1/4)
KEYCHAIN_SERVICE = "pai-edh"
STATE_SCHEMA = 1
ENV_TOKEN = "PAI_EDH_TOKEN"
ENV_USER = "PAI_EDH_USER"
ENV_STATE_DIR = "PAI_EDH_STATE_DIR"
_MACHINE_ROLE_METHODS = ("iam-role", "container-role", "ec2-credentials-file")

# ----------------------------------------------------------------------------------------------- redaction

REDACTED = "[REDACTED]"
SECRET_KEYS = frozenset({
    "token", "password", "passwd", "authtoken", "auth_token", "session_token", "authentication_token",
    "connection_string", "session_local_admin_password", "session_screenshot_url", "secret_string",
    "x-edh-token", "x-edh-password",
})
_TOKEN_RE = re.compile(r"edh_[A-Za-z0-9!@#$%^&*_=+\-]{40,}")
_KEY_ALT = (r"(?:x-edh-token|x-edh-password|x-amz-signature|x-amz-security-token|authtoken|auth_token|"
            r"session_token|authentication_token|connection_string|session_local_admin_password|"
            r"password|passwd|token)")
_KV_QUOTED_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(" + _KEY_ALT + r"[\"']?\s*[:=]\s*)([\"'])(.*?)(?<!\\)\2")
_PLAIN_VALUE = r"(?:edh_\[REDACTED\]|[^\s\"'&,;}\]])+"
# key=value, and key:value without a space: always a value.
_KV_PLAIN_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(" + _KEY_ALT + r"\s*(?:=\s*|:(?=\S)))(?!\[REDACTED\])"
                          r"(" + _PLAIN_VALUE + r")")
# "key: value": a value unless a further word follows on the same line, which makes it a sentence ("the token: it
# is invalid", "own token: sign in with ..."). The value is matched atomically (a capturing lookahead), so a
# sentence is never cut into a redacted prefix and a kept rest.
_KV_SPACED_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(" + _KEY_ALT + r"\s*:[ \t]+)(?!\[REDACTED\])"
                           r"(?=(?P<value>" + _PLAIN_VALUE + r"))(?P=value)(?![ \t]+\w)")
_AUTH_HEADER_RE = re.compile(r"(?i)((?:proxy-)?authorization\s*:\s*)(.+)")
_SECRET_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])((?:x-edh-token|x-edh-password)\s*:\s*)(?!\[REDACTED\])(\S[^\r\n]*)")
_known_secrets: set = set()


def register_secret(value: Any) -> None:
    """Remember a secret value so that ``redact`` removes it wherever it appears."""
    if isinstance(value, str) and len(value) >= 6:
        _known_secrets.add(value)


def redact(text: Any) -> str:
    """Remove tokens, passwords and other credentials from text before it is printed or logged."""
    if text is None:
        return ""
    out = text if isinstance(text, str) else str(text)
    for secret in sorted(_known_secrets, key=len, reverse=True):
        if secret in out:
            out = out.replace(secret, REDACTED)
    out = _TOKEN_RE.sub("edh_" + REDACTED, out)
    out = _AUTH_HEADER_RE.sub(lambda m: m.group(1) + REDACTED, out)
    out = _SECRET_HEADER_RE.sub(lambda m: m.group(1) + REDACTED, out)
    out = _KV_QUOTED_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}{m.group(2)}", out)
    out = _KV_PLAIN_RE.sub(lambda m: m.group(1) + REDACTED, out)
    return _KV_SPACED_RE.sub(lambda m: m.group(1) + REDACTED, out)


def _is_secret_value(value: Any) -> bool:
    if value is None or isinstance(value, (bool, Mapping, list, tuple)):
        return False
    return value != ""


def redact_obj(obj: Any) -> Any:
    """Redacted deep copy of JSON-like data: string values of secret keys are blanked, every string is scrubbed.

    A secret key holding an object (for example ``"token": {"id": 4, "hint": "..."}``) keeps its metadata.
    """
    if isinstance(obj, Mapping):
        return {k: (REDACTED if str(k).lower() in SECRET_KEYS and _is_secret_value(v) else redact_obj(v))
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact(obj)
    return obj


# ----------------------------------------------------------------------------------------------- time

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: Any) -> datetime | None:
    """Parse EDH and ISO 8601 times (``...Z``, ``...+00:00``, EDH's ``...+00:00Z``, naive = UTC)."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, timezone.utc)
    else:
        text = str(value).strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1]
            if not re.search(r"[+-]\d{2}:?\d{2}$", text):
                text += "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError(f"unrecognized time {value!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_time(dt: datetime | None) -> str | None:
    """ISO 8601 UTC with ``Z``, to the second."""
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------------------------------------- record

@dataclass(repr=False)
class TokenRecord:
    """An EDH scoped token and what the CLI knows about it. ``repr`` never shows the token."""

    user: str
    token: str
    token_id: int | None = None
    expires_at: Any = None
    name: str | None = None
    renewable: bool | None = None
    renewal_hours: int | None = None
    endpoint: str | None = None
    tls_pin_sha256: str | None = None
    cluster_id: str | None = None

    def __post_init__(self):
        if self.token_id not in (None, ""):
            self.token_id = int(self.token_id)
        else:
            self.token_id = None
        self.expires_at = parse_time(self.expires_at)
        if self.renewal_hours not in (None, ""):
            self.renewal_hours = int(self.renewal_hours)
        register_secret(self.token)

    @property
    def hint(self) -> str:
        """EDH's own hint form: the first 8 and last 3 characters."""
        return f"{self.token[:8]}...{self.token[-3:]}" if self.token else ""

    def remaining(self, now: datetime | None = None) -> timedelta | None:
        if self.expires_at is None:
            return None
        return self.expires_at - (now or utcnow())

    def public(self) -> dict:
        """Printable metadata (no token)."""
        return {"user": self.user, "token_id": self.token_id, "hint": self.hint, "name": self.name,
                "expires_at": format_time(self.expires_at), "renewable": self.renewable}

    def to_secret(self) -> dict:
        return {"cluster_id": self.cluster_id, "endpoint": self.endpoint, "user": self.user,
                "token": self.token, "token_id": self.token_id, "token_name": self.name,
                "expires_at": format_time(self.expires_at), "renewable": self.renewable,
                "renewal_hours": self.renewal_hours, "tls_cert_sha256": self.tls_pin_sha256}

    @classmethod
    def from_secret(cls, data: Mapping, **defaults) -> "TokenRecord":
        merged = {**defaults, **{k: v for k, v in data.items() if v not in (None, "")}}
        return cls(user=merged.get("user"), token=merged.get("token"), token_id=merged.get("token_id"),
                   expires_at=merged.get("expires_at"), name=merged.get("token_name") or merged.get("name"),
                   renewable=merged.get("renewable"), renewal_hours=merged.get("renewal_hours"),
                   endpoint=merged.get("endpoint"), tls_pin_sha256=merged.get("tls_cert_sha256"),
                   cluster_id=merged.get("cluster_id"))

    def __repr__(self) -> str:
        return (f"TokenRecord(user={self.user!r}, token_id={self.token_id!r}, hint={self.hint!r}, "
                f"expires_at={format_time(self.expires_at)!r})")

    __str__ = __repr__


# ----------------------------------------------------------------------------------------------- helpers

def state_dir(environ: Mapping | None = None) -> Path:
    """Directory of the owner-only state files."""
    env = os.environ if environ is None else environ
    if env.get(ENV_STATE_DIR):
        return Path(env[ENV_STATE_DIR]).expanduser()
    if os.name == "nt" and env.get("APPDATA"):
        return Path(env["APPDATA"]) / "pai" / "edh"
    base = Path(env["XDG_CONFIG_HOME"]).expanduser() if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "pai" / "edh"


def renew_threshold(extension_hours: Any = None) -> timedelta:
    """Remaining lifetime below which the CLI renews a token that EDH extends by ``extension_hours``.

    72 h, or three quarters of the renewal length when that is shorter (24 h policy: 18 h). EDH sets the new
    expiry to now + the renewal length, so every renewal gains at least a quarter of it and never shortens the
    token, while the threshold stays long enough to carry the token over a night without commands.
    """
    try:
        extension = float(extension_hours) if extension_hours not in (None, "") else DEFAULT_RENEWAL_HOURS
    except (TypeError, ValueError):
        extension = DEFAULT_RENEWAL_HOURS
    extension = extension if extension > 0 else DEFAULT_RENEWAL_HOURS
    return timedelta(hours=min(RENEW_WITHIN_HOURS, extension * RENEW_SHARE))


def _owner_only(path: Path) -> bool:
    """True when neither the file nor its directory is open to other users (POSIX; always True on Windows)."""
    if os.name == "nt":
        return True
    try:
        return all(stat.S_IMODE(p.stat().st_mode) & 0o077 == 0 for p in (path, path.parent))
    except OSError:
        return False


def remembered_login(cluster_id: str | None = None, environ: Mapping | None = None) -> dict:
    """What the last ``pai edh login`` on this machine remembered: ``cluster_id``, ``endpoint``, ``user`` and
    ``tls_cert_sha256`` (non-secret values only; never the token).

    Without ``cluster_id`` the only state file present is used (none with several). Only an owner-only state
    file in an owner-only directory counts: anyone else who could change it could point this user's commands
    at another server. Unreadable or unsafe files count as nothing remembered.
    """
    directory = state_dir(environ)
    try:
        if cluster_id:
            if not CLUSTER_ID_RE.match(str(cluster_id)):
                return {}
            cid = str(cluster_id)
        else:
            ids = state_cluster_ids(directory) if directory.is_dir() else []
            if len(ids) != 1:
                return {}
            cid = ids[0]
        # The regular login first; an EDH admin who only signed in with the operator role is remembered too.
        path = next((p for p in (directory / f"{cid}{_ROLE_STATE_SUFFIX[r]}.json" for r in STORE_ROLES)
                     if p.is_file()), None)
        if path is None or not _owner_only(path):
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("cluster_id") not in (None, cid):
        return {}
    out = {"cluster_id": cid}
    endpoint = data.get("endpoint")
    if isinstance(endpoint, str) and endpoint:
        from pai.edh.config import validate_endpoint

        try:
            out["endpoint"] = validate_endpoint(endpoint)
        except EdhConfigError:
            pass
    user = data.get("user")
    if isinstance(user, str) and USER_RE.match(user):
        out["user"] = user
    pin = data.get("tls_cert_sha256")
    if isinstance(pin, str) and re.fullmatch(r"[0-9a-f]{64}", pin):
        out["tls_cert_sha256"] = pin
    return out


def state_cluster_ids(directory: Path, role: str | None = None) -> list:
    """The cluster ids that have a state file in ``directory``: of one role, or of either role (``None``)."""
    ids = set()
    for name in (STORE_ROLES if role is None else (role,)):
        suffix = f"{_ROLE_STATE_SUFFIX[name]}.json"
        for path in directory.glob(f"edh-*{suffix}"):
            stem = path.name[:-len(suffix)]
            if CLUSTER_ID_RE.match(stem):
                ids.add(stem)
    return sorted(ids)


def admin_store(settings, **kwargs) -> "TokenStore":
    """The token store of an EDH admin's commands: this computer's operator token (``pai edh login --role
    operator``) when there is one, else the regular store, for example ``PAI_EDH_TOKEN`` in automation. EDH's own
    admin check decides whether the token may change anything."""
    operator = TokenStore(settings, role="operator", **kwargs)
    try:
        if operator.find() is not None:
            return operator
    except EdhConfigError:
        pass  # an operator token of another user or cluster: the regular store decides
    return TokenStore(settings, **kwargs)


def _platform() -> str:
    return sys.platform


def _run(cmd: list, input_text: str | None = None, timeout: int = 20) -> subprocess.CompletedProcess:
    # Fixed argv (no shell); secrets travel on stdin only, never in the argument list.
    return subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)  # nosemgrep


def _aws_session(profile: str | None, region: str | None):
    import boto3  # lazy: keeps `pai --help` fast

    return boto3.session.Session(profile_name=profile or None, region_name=region or None)


def _client_error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code") or type(exc).__name__)


def _errors():
    from pai.edh import client  # lazy: client imports this module

    return client


def _host(url: str | None) -> str | None:
    if not url:
        return None
    from urllib.parse import urlsplit

    return (urlsplit(url).hostname or "").lower() or None


def _check_mode(path: Path, kind: str) -> None:
    if os.name == "nt":
        return  # Windows reports synthesized mode bits; the per-user profile ACL protects the file.
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        wanted = "700" if kind == "directory" else "600"
        raise _errors().EdhAuthError(
            None, f"refusing to use the token {kind} {path}: other users can access it "
                  f"(mode {mode:o}). Fix it with: chmod {wanted} '{path}'")


# ----------------------------------------------------------------------------------------------- store

class TokenStore:
    """Layered token store for one EDH cluster and user. See the module documentation for the layers."""

    def __init__(self, settings, *, layers: Iterable[str] | None = None, environ: Mapping | None = None,
                 state_dir_path: str | os.PathLike | None = None, role: str = "user"):
        if role not in STORE_ROLES:
            raise ValueError(f"unknown token role {role!r}")
        self.settings = settings
        self.role = role
        self._env = os.environ if environ is None else environ
        self.layers = tuple(layers) if layers else LAYERS
        unknown = [layer for layer in self.layers if layer not in LAYERS]
        if unknown:
            raise ValueError(f"unknown token store layer(s): {', '.join(unknown)}")
        if role == "operator":  # an operator token stays on this computer
            self.layers = tuple(layer for layer in self.layers if layer != "secretsmanager")
        self._state_dir = Path(state_dir_path) if state_dir_path else None
        self._source = "none"
        self._record: TokenRecord | None = None
        self._sm = None
        self._sm_checked = False
        self._sm_skipped: str | None = None
        self._sm_value: dict | None = None
        self.warnings: list = []

    # -- identity -------------------------------------------------------------------------------------

    @property
    def source(self) -> str:
        """Layer the current token came from (or was saved to): env, secretsmanager, keychain, file, none."""
        return self._source

    def _warn(self, message: str) -> None:
        message = redact(message)
        if message not in self.warnings:
            self.warnings.append(message)

    def state_dir(self) -> Path:
        return self._state_dir or state_dir(self._env)

    def cluster_id(self) -> str | None:
        """The settings' cluster id, else the only state file of this role present."""
        if self.settings.cluster_id:
            return self.settings.cluster_id
        directory = self.state_dir()
        if "file" in self.layers and directory.is_dir():
            ids = state_cluster_ids(directory, self.role)
            if len(ids) == 1:
                return ids[0]
            if len(ids) > 1:
                raise EdhConfigError(f"several EDH clusters have state files ({', '.join(ids)}): "
                                     "pass --cluster-id or set PAI_EDH_CLUSTER")
        return None

    def state_path(self) -> Path | None:
        cid = self.cluster_id()
        return self.state_dir() / f"{cid}{_ROLE_STATE_SUFFIX[self.role]}.json" if cid else None

    def user(self) -> str | None:
        """The settings' user, else the user remembered by the last login on this machine."""
        if self.settings.user:
            return self.settings.user
        state = self._read_state()
        user = state.get("user") if state else None
        return user if isinstance(user, str) and USER_RE.match(user) else None

    def secret_id(self, user: str | None = None) -> str | None:
        if self.settings.token_secret_id:
            return self.settings.token_secret_id
        user = user or self.user()
        cid = self.cluster_id()
        return f"{SECRET_ID_PREFIX}/{cid}/{user}" if cid and user else None

    # -- lookup ---------------------------------------------------------------------------------------

    def find(self, refresh: bool = False) -> TokenRecord | None:
        """The token from the highest layer that has one, or None."""
        if self._record is not None and not refresh:
            return self._record
        for layer in self.layers:
            record = getattr(self, f"_get_{layer}")()
            if record is not None:
                self._bind(record)
                self._record, self._source = record, layer
                return record
        self._record, self._source = None, "none"
        return None

    def get(self, refresh: bool = False) -> TokenRecord:
        """The current token; raises ``EdhNotLoggedIn`` (exit 3) when no layer holds one."""
        record = self.find(refresh=refresh)
        if record is None:
            hint = "run `pai edh login`"
            state = self._read_state(quiet=True) or {}
            if state.get("token_store") == "secretsmanager":
                hint = (f"the token is kept in AWS Secrets Manager ({state.get('secret_id')}); refresh your AWS "
                        "credentials (for example `aws sso login`) or run `pai edh login`")
            raise _errors().EdhNotLoggedIn(None, f"not logged in to EDH: {hint}")
        return record

    def _bind(self, record: TokenRecord) -> None:
        """Refuse a stored token that belongs to another cluster, user or endpoint."""
        cid = self.settings.cluster_id
        if cid and record.cluster_id and record.cluster_id != cid:
            raise EdhConfigError(f"the stored token belongs to cluster {record.cluster_id}, not {cid}")
        record.cluster_id = record.cluster_id or self.cluster_id()
        if self.settings.user and record.user != self.settings.user:
            raise EdhConfigError(f"the stored token belongs to user {record.user}, not {self.settings.user}")
        if self.settings.endpoint and record.endpoint and _host(record.endpoint) != _host(self.settings.endpoint):
            raise EdhConfigError(
                f"the stored token was issued by {_host(record.endpoint)}, but the endpoint is "
                f"{_host(self.settings.endpoint)}; refusing to send it elsewhere. Run `pai edh login` again")
        if not record.user or not USER_RE.match(record.user):
            raise EdhConfigError("the stored token has no valid user name")

    def _get_env(self) -> TokenRecord | None:
        token = (self._env.get(ENV_TOKEN) or "").strip()
        if not token:
            return None
        user = (self._env.get(ENV_USER) or self.settings.user or "").strip()
        if not user:
            raise EdhConfigError(f"{ENV_TOKEN} is set but {ENV_USER} is not")
        return TokenRecord(user=user, token=token, cluster_id=self.settings.cluster_id,
                           endpoint=self.settings.endpoint)

    # -- Secrets Manager ------------------------------------------------------------------------------

    def _recorded_elsewhere(self) -> bool:
        """True when this machine's state file says the token lives in the keychain or the file."""
        state = self._read_state(quiet=True) or {}
        return state.get("token_store") in ("keychain", "file")

    def _sm_note(self, message: str, reading: bool) -> None:
        """Warn about Secrets Manager, except on lookups whose token the state file places in another layer."""
        if reading and self._recorded_elsewhere():
            return
        self._warn(message)

    def _sm_client(self, reading: bool = False):
        if self._sm_checked:
            if self._sm is None and self._sm_skipped:
                self._sm_note(self._sm_skipped, reading)
            return self._sm
        self._sm_checked = True
        try:
            session = _aws_session(self.settings.aws_profile, self.settings.region)
            credentials = session.get_credentials()
        except ImportError:
            return None
        except Exception as exc:  # profile not found, broken config
            self._sm_skipped = f"AWS Secrets Manager skipped: {_client_error_code(exc)}"
        else:
            if credentials is None:
                return None
            if getattr(credentials, "method", "") in _MACHINE_ROLE_METHODS and not self.settings.token_secret_id:
                self._sm_skipped = ("AWS Secrets Manager skipped: the AWS credentials belong to a shared machine "
                                    "role; set edh.tokenSecretId to use them on purpose")
            else:
                try:
                    self._sm = session.client("secretsmanager")
                except Exception as exc:  # botocore's NoRegionError, an invalid Region name
                    if type(exc).__name__ == "NoRegionError":
                        # Nothing in edh.region, AWS_DEFAULT_REGION, aws.region or the AWS profile: never guess.
                        self._sm_skipped = ("AWS Secrets Manager skipped: no AWS Region is set; set edh.region to "
                                            "the Region of EDH (or AWS_DEFAULT_REGION)")
                    else:
                        self._sm_skipped = f"AWS Secrets Manager skipped: {_client_error_code(exc)}"
        if self._sm is None and self._sm_skipped:
            self._sm_note(self._sm_skipped, reading)
        return self._sm

    def _get_secretsmanager(self) -> TokenRecord | None:
        secret_id = self.secret_id()
        if not secret_id:
            return None
        client = self._sm_client(reading=True)
        if client is None:
            return None
        try:
            value = client.get_secret_value(SecretId=secret_id).get("SecretString")
        except Exception as exc:
            code = _client_error_code(exc)
            if code != "ResourceNotFoundException":
                self._sm_note(f"AWS Secrets Manager: cannot read {secret_id} ({code}); trying the next store",
                              reading=True)
            return None
        try:
            data = json.loads(value or "{}")
        except ValueError:
            self._warn(f"AWS Secrets Manager: {secret_id} does not hold JSON; ignoring it")
            return None
        if not isinstance(data, dict):
            return None
        self._sm_value = data
        if not data.get("token"):
            return None  # logged out (the store keeps the secret but removes the token)
        return TokenRecord.from_secret(data, user=self.user(), cluster_id=self.cluster_id())

    def _put_secretsmanager(self, record: TokenRecord) -> bool:
        secret_id = self.secret_id(record.user)
        client = self._sm_client()
        if not secret_id or client is None:
            return False
        if self._sm_value is None:
            try:
                self._sm_value = json.loads(client.get_secret_value(SecretId=secret_id).get("SecretString") or "{}")
            except Exception:
                self._sm_value = {}
        value = {**(self._sm_value or {}), **record.to_secret()}
        body = json.dumps(value)
        try:
            client.put_secret_value(SecretId=secret_id, SecretString=body)
        except Exception as exc:
            if _client_error_code(exc) != "ResourceNotFoundException":
                raise
            create = dict(Name=secret_id, SecretString=body,
                          Description="EDH API token for the pai CLI (written by pai edh login)",
                          Tags=[{"Key": "Project", "Value": "physical-ai"}, {"Key": "pai:protected", "Value": "true"}])
            kms_key = getattr(self.settings, "token_secret_kms_key_id", None)
            if kms_key:  # edh.tokenSecretKmsKeyId; without it Secrets Manager uses the AWS managed key
                create["KmsKeyId"] = kms_key
            client.create_secret(**create)
        self._sm_value = value
        return True

    def _delete_secretsmanager(self) -> bool:
        secret_id = self.secret_id()
        client = self._sm_client(reading=True)
        if not secret_id or client is None:
            return False
        try:
            current = json.loads(client.get_secret_value(SecretId=secret_id).get("SecretString") or "{}")
        except Exception as exc:
            if _client_error_code(exc) == "ResourceNotFoundException" or self._recorded_elsewhere():
                return False  # nothing there, or the token of this machine lives in the keychain or the file
            raise
        if not current.get("token"):
            return False
        tombstone = {k: current.get(k) for k in ("cluster_id", "endpoint", "user", "tls_cert_sha256",
                                                 "tls_cert_acm_arn") if current.get(k)}
        tombstone.update({"token": None, "logged_out_at": format_time(utcnow())})
        client.put_secret_value(SecretId=secret_id, SecretString=json.dumps(tombstone))
        self._sm_value = tombstone
        return True

    # -- OS keychain ----------------------------------------------------------------------------------

    def _keychain_backend(self) -> str | None:
        platform = _platform()
        if platform == "darwin" and shutil.which("security"):
            return "macos"
        if platform.startswith("linux") and shutil.which("secret-tool"):
            return "secret-tool"
        return None

    def _keychain_account(self, user: str | None = None) -> str | None:
        cid, user = self.cluster_id(), user or self.user()
        return f"{cid}/{user}{_ROLE_KEYCHAIN_SUFFIX[self.role]}" if cid and user else None

    def _keychain_read(self, backend: str, account: str) -> str | None:
        if backend == "macos":
            result = _run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"])
        else:
            result = _run(["secret-tool", "lookup", "service", KEYCHAIN_SERVICE, "account", account])
        return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None

    def _get_keychain(self) -> TokenRecord | None:
        backend, account = self._keychain_backend(), self._keychain_account()
        if not backend or not account:
            return None
        try:
            blob = self._keychain_read(backend, account)
            if not blob:
                return None
            data = json.loads(base64.b64decode(blob.encode("ascii"), validate=True).decode("utf-8"))
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            self._warn(f"OS keychain: cannot read the token ({type(exc).__name__}); trying the next store")
            return None
        if not isinstance(data, dict) or not data.get("token"):
            return None
        return TokenRecord.from_secret(data, user=self.user(), cluster_id=self.cluster_id())

    def _put_keychain(self, record: TokenRecord) -> bool:
        backend, account = self._keychain_backend(), self._keychain_account(record.user)
        if not backend or not account:
            return False
        blob = base64.b64encode(json.dumps(record.to_secret()).encode("utf-8")).decode("ascii")
        if backend == "macos":
            # `security -i` reads the command from stdin, so the token never shows in `ps`.
            result = _run(["security", "-i"],
                          input_text=f"add-generic-password -U -s {KEYCHAIN_SERVICE} -a {account} -w {blob}\n")
        else:
            result = _run(["secret-tool", "store", "--label", f"pai edh token {account}",
                           "service", KEYCHAIN_SERVICE, "account", account], input_text=blob)
        if result.returncode != 0 or self._keychain_read(backend, account) != blob:
            raise OSError("the OS keychain did not store the token")
        return True

    def _delete_keychain(self) -> bool:
        backend, account = self._keychain_backend(), self._keychain_account()
        if not backend or not account or not self._keychain_read(backend, account):
            return False
        if backend == "macos":
            result = _run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account])
        else:
            result = _run(["secret-tool", "clear", "service", KEYCHAIN_SERVICE, "account", account])
        return result.returncode == 0

    # -- state file -----------------------------------------------------------------------------------

    def _read_state(self, quiet: bool = False) -> dict | None:
        if "file" not in self.layers:
            return None
        try:
            path = self.state_path()
        except EdhConfigError:
            if quiet:
                return None
            raise
        if path is None or not path.is_file():
            return None
        if not quiet:
            _check_mode(path.parent, "directory")
            _check_mode(path, "file")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if not quiet:
                self._warn(f"ignoring the unreadable state file {path}")
            return None
        return data if isinstance(data, dict) else None

    def _get_file(self) -> TokenRecord | None:
        state = self._read_state()
        if not state or not state.get("token"):
            return None
        return TokenRecord.from_secret(state, cluster_id=self.cluster_id())

    def _write_state(self, record: TokenRecord, token_store: str) -> Path:
        path = self.state_path() or (self.state_dir() / f"{record.cluster_id}.json")
        directory = path.parent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            os.chmod(directory, 0o700)
        data = record.to_secret()
        data.update({"schema_version": STATE_SCHEMA, "token_store": token_store,
                     "secret_id": self.secret_id(record.user) if token_store == "secretsmanager" else None,
                     "updated_at": format_time(utcnow())})
        if token_store != "file":
            data["token"] = None  # the token lives in the store named above
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=directory)  # created 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({k: v for k, v in data.items() if v is not None or k == "token"}, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return path

    def _put_file(self, record: TokenRecord) -> bool:
        self._write_state(record, "file")
        return True

    def remember(self, record: TokenRecord, layer: str) -> Path | None:
        """Record on this machine where an existing token lives, without storing the token again.

        Writes the state file (user, endpoint, cluster id, certificate pin and token metadata; the token itself
        only when the file is its store), so that later commands find a token that another machine put into
        Secrets Manager. Returns the state file, or None when this store has no file layer.
        """
        if layer not in WRITABLE_LAYERS:
            raise ValueError(f"cannot remember tokens kept in {layer!r}")
        if "file" not in self.layers:
            return None
        record.cluster_id = record.cluster_id or self.cluster_id()
        if not record.cluster_id:
            raise EdhConfigError("no EDH cluster id: set edh.clusterId or PAI_EDH_CLUSTER")
        record.endpoint = record.endpoint or self.settings.endpoint
        record.tls_pin_sha256 = record.tls_pin_sha256 or self.settings.tls_pin_sha256
        path = self._write_state(record, layer)
        self._record, self._source = record, layer
        return path

    def _delete_file(self) -> bool:
        path = self.state_path()
        if path is None or not path.exists():
            return False
        path.unlink()
        return True

    # -- write ----------------------------------------------------------------------------------------

    def save(self, record: TokenRecord, target: str | None = None) -> str:
        """Store the token and return the layer used.

        Without ``target`` it goes back to the layer it came from, or, for a new token, to the first layer
        that works: Secrets Manager, then the keychain, then the file. The state file records the user and
        metadata in every case (the token itself only when the file is the store).
        """
        if target is not None and target not in WRITABLE_LAYERS:
            raise ValueError(f"cannot write tokens to {target!r}")
        record.cluster_id = record.cluster_id or self.cluster_id()
        if not record.cluster_id:
            raise EdhConfigError("no EDH cluster id: set edh.clusterId or PAI_EDH_CLUSTER")
        record.endpoint = record.endpoint or self.settings.endpoint
        record.tls_pin_sha256 = record.tls_pin_sha256 or self.settings.tls_pin_sha256
        if target:
            targets = [target]
        elif self._source in WRITABLE_LAYERS:
            targets = [self._source]
        else:
            targets = [layer for layer in self.layers if layer in WRITABLE_LAYERS]
        for layer in targets:
            try:
                stored = getattr(self, f"_put_{layer}")(record)
            except EdhConfigError:
                raise
            except Exception as exc:
                self._warn(f"could not store the token in {layer} ({_client_error_code(exc)})")
                continue
            if stored:
                if layer != "file" and "file" in self.layers:
                    self._write_state(record, layer)
                self._record, self._source = record, layer
                return layer
        raise _errors().EdhError(None, "no token store is available: tried " + ", ".join(targets))

    def delete(self) -> list:
        """Remove the token from every writable layer. Returns the layers it was removed from."""
        removed = []
        for layer in WRITABLE_LAYERS:
            if layer not in self.layers:
                continue
            try:
                if getattr(self, f"_delete_{layer}")():
                    removed.append(layer)
            except EdhConfigError:
                raise
            except Exception as exc:
                self._warn(f"could not remove the token from {layer} ({_client_error_code(exc)})")
        self._record, self._source = None, "none"
        return removed

    # -- renewal --------------------------------------------------------------------------------------

    def renew_if_needed(self, client, now: datetime | None = None) -> bool:
        """Renew the token through ``client`` once less than ``renew_threshold`` remains.

        Returns True when the token was renewed. Tokens from the environment are never renewed. A refused
        renewal (HTTP 403) is a warning; the token stays valid until it expires.
        """
        record = self.find()
        if record is None or self._source == "env" or record.renewable is False:
            return False
        now = now or utcnow()
        if record.token_id is None or record.expires_at is None:
            self._learn_metadata(client, record)
            if record.token_id is None or record.expires_at is None:
                return False
        if record.remaining(now) >= renew_threshold(record.renewal_hours):
            return False
        errors = _errors()
        try:
            message = client.request("POST", f"/api/user/tokens/{record.token_id}/renew")
        except errors.EdhAuthError as exc:
            if exc.status == 403:
                record.renewable = False
                self._save_quietly(record)
                self._warn(f"EDH refused to renew the token ({exc.message}); it stays valid until "
                           f"{format_time(record.expires_at)}, then run `pai edh login`")
                return False
            raise
        except errors.EdhNotFound:
            self._warn("EDH does not know this token any more: run `pai edh login`")
            return False
        expires = parse_time((message or {}).get("expires_at")) if isinstance(message, dict) else None
        if expires is None:
            self._warn("EDH renewed the token but returned no expiry")
            return False
        record.renewal_hours = max(1, round((expires - now).total_seconds() / 3600))
        record.expires_at = expires
        try:
            used_up = message.get("max_renewals") is not None and \
                int(message.get("renewal_count")) >= int(message.get("max_renewals"))
        except (TypeError, ValueError):
            used_up = False
        if used_up:  # EDH refuses further renewals: say so now, while there is time to sign in again
            record.renewable = False
            self._warn(f"EDH renewed the token for the last time (all {message.get('max_renewals')} renewals are "
                       f"used): it expires at {format_time(expires)}; run `pai edh login` before then")
        self._save_quietly(record)
        return True

    def _learn_metadata(self, client, record: TokenRecord) -> None:
        """Fill in token id and expiry from ``GET /api/user/tokens`` by matching EDH's token hint."""
        try:
            tokens = client.request("GET", "/api/user/tokens")
        except _errors().EdhError:
            return
        for item in tokens if isinstance(tokens, list) else []:
            if isinstance(item, dict) and item.get("hint") == record.hint:
                record.token_id = record.token_id or item.get("id")
                record.expires_at = record.expires_at or parse_time(item.get("expires_at"))
                record.name = record.name or item.get("name")
                if record.renewable is None and item.get("renewable") is not None:
                    record.renewable = bool(item.get("renewable"))
                record.__post_init__()
                return

    def _save_quietly(self, record: TokenRecord) -> None:
        if self._source not in WRITABLE_LAYERS:
            return
        try:
            self.save(record)
        except Exception as exc:
            self._warn(f"the renewed token could not be saved ({_client_error_code(exc)})")

    def describe(self) -> dict:
        """Printable summary of where the token is and what it is (no secrets)."""
        record = self._record
        path = None
        try:
            path = self.state_path()
        except EdhConfigError:
            pass
        return {"source": self._source, "secret_id": self.secret_id() if self._source == "secretsmanager" else None,
                "state_file": str(path) if path else None, **(record.public() if record else {})}
