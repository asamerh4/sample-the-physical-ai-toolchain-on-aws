"""`pai edh admin user`: EDH directory accounts for the toolchain's users, managed by an EDH administrator.

Onboard a user in two commands:

    pai edh admin user add alice --email alice@example.com    # an EDH administrator
    pai edh login --user alice                                 # alice, on her computer

`add` creates the directory account with a random password that meets EDH's complexity rules (20 characters
from four character classes, never containing the user or person names), adds the account to the
`pai-users` group, and delivers the password once: printed on the administrator's terminal (the default), or, for
scripts and many users, written into a NEW owner-only file (`--password-file`, mode 0600, never an existing
file and never inside this repository) for the administrator's own secure channel. The CLI keeps no copy: the
password is never stored in AWS, never logged and never part of `--json` output. The user changes it at the
first portal sign-in (My Account, Change my password).

Every command runs with the administrator's own EDH token, created with `pai edh login --user <admin> --role
operator`, and refuses to run when that token's user is not an EDH administrator. On a cluster connected to an
existing Active Directory or OpenLDAP, EDH refuses directory writes; the directory's owner then manages the
accounts there.

Offboarding: `remove` revokes the user's API tokens, deletes the directory account (EDH moves the home
directory to a backup folder) and, after a confirmation, deletes the user's token secret.
"""

from __future__ import annotations

import csv
import os
import re
import secrets
import sys
from dataclasses import dataclass, field
from email.utils import parseaddr
from pathlib import Path

import click

from pai.edh.cmd_login import (
    EXIT_AUTH,
    EXIT_EDH,
    EXIT_NOT_FOUND,
    EXIT_USAGE,
    LOGIN_NAME_RE,
    Failure,
    Invocation,
    edh_text,
    failure_from_edh,
    json_option,
    login_name,
    table,
    yes_option,
)

USER_PATH = "/api/ldap/user"
USERS_PATH = "/api/ldap/users"
SUDO_PATH = "/api/ldap/sudo"
GROUP_PATH = "/api/ldap/group"
RESET_PATH = "/api/user/reset_password"
ADMIN_TOKENS_PATH = "/api/admin/tokens"

DEFAULT_GROUPS = ("pai-users",)
PASSWORD_LENGTH = 20
SECRET_PREFIX = "physical-ai/edh"
OPERATOR_HINT = "Sign in with an EDH admin account: pai edh login --user <admin> --role operator"
# The checkout this CLI runs from (editable install): a password file must never land inside it.
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

# EDH's rules: person names (DIRECTORY_PERSON_NAME_REGEX) and the AWS Directory Service password complexity
# (8 to 64 characters, three of the four classes upper case, lower case, digits and other characters).
PERSON_NAME_RE = re.compile(r'^[^,+"\\<>;=*()\x00\r\n]{1,64}$')
GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DS_COMPLEXITY_RE = re.compile(
    r"(?=^.{8,64}$)((?=.*\d)(?=.*[A-Z])(?=.*[a-z])|(?=.*\d)(?=.*[^A-Za-z0-9\s])(?=.*[a-z])|"
    r"(?=.*[^A-Za-z0-9\s])(?=.*[A-Z])(?=.*[a-z])|(?=.*\d)(?=.*[A-Z])(?=.*[^A-Za-z0-9\s]))^.*")
# No look-alike characters (0 O 1 l I) and no characters that shells, CSV or URLs treat specially.
_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_LOWER = "abcdefghijkmnopqrstuvwxyz"
_DIGITS = "23456789"
_SYMBOLS = "-_+=@%"

CSV_FIELDS = ("user", "email", "first_name", "last_name", "sudo", "groups")
CSV_ALIASES = {"name": "user", "username": "user", "login": "user", "mail": "email", "first": "first_name",
               "given_name": "first_name", "last": "last_name", "surname": "last_name",
               "family_name": "last_name", "admin": "sudo", "sudoers": "sudo", "group": "groups"}
_TRUE, _FALSE = {"1", "true", "yes", "y"}, {"", "0", "false", "no", "n"}


# Indirections that the tests replace.
def _terminal_out() -> bool:
    return sys.stdout.isatty()


def _aws_session(settings):
    import boto3  # lazy: keeps `pai --help` fast

    return boto3.session.Session(profile_name=settings.aws_profile or None, region_name=settings.region or None)


def _now():
    from pai.edh.credentials import utcnow

    return utcnow()


def _when_text(moment) -> str:
    from pai.edh.credentials import format_time

    return format_time(moment)


# ---------------------------------------------------------------------------------------------------------
# Passwords, names and CSV
# ---------------------------------------------------------------------------------------------------------

def _name_parts(*names) -> set:
    parts = set()
    for name in names:
        if not name:
            continue
        lowered = str(name).lower()
        parts.add(lowered)
        parts.update(re.split(r"[\s._,-]+", lowered))
    return {p for p in parts if len(p) >= 3}


def generate_password(user: str, first_name: str | None = None, last_name: str | None = None,
                      length: int = PASSWORD_LENGTH) -> str:
    """A random initial password that EDH accepts on every directory type it manages."""
    alphabet = _UPPER + _LOWER + _DIGITS + _SYMBOLS
    banned = _name_parts(user, first_name, last_name)
    rng = secrets.SystemRandom()
    while True:
        chars = [rng.choice(_UPPER), rng.choice(_LOWER), rng.choice(_DIGITS), rng.choice(_SYMBOLS)]
        chars += [rng.choice(alphabet) for _ in range(length - len(chars))]
        rng.shuffle(chars)
        password = "".join(chars)
        if DS_COMPLEXITY_RE.search(password) and not any(part in password.lower() for part in banned):
            return password


def valid_email(value: str) -> bool:
    value = (value or "").strip()
    address = parseaddr(value)[1]
    return bool(address) and address == value and re.match(r"^[^@\s,;<>]+@[^@\s,;<>]+$", value) is not None


@dataclass
class UserSpec:
    user: str
    email: str
    first_name: str | None = None
    last_name: str | None = None
    sudo: bool = False
    groups: tuple = field(default_factory=lambda: DEFAULT_GROUPS)
    line: int | None = None


def check_spec(user, email, first_name=None, last_name=None, groups=()) -> list:
    """Problems with one user's fields (empty when EDH will accept them)."""
    problems = []
    if not LOGIN_NAME_RE.match(user or ""):
        problems.append(f"invalid user name {user!r} (a-z, 0-9, '.', '_' and '-'; at most 32 characters)")
    if not valid_email(email):
        problems.append(f"invalid email address {email!r}")
    for label, value in (("first name", first_name), ("last name", last_name)):
        if value and not PERSON_NAME_RE.match(value):
            problems.append(f"invalid {label} {value!r}")
    for group in groups:
        if not GROUP_RE.match(group):
            problems.append(f"invalid group name {group!r}")
    return problems


def _split_groups(value: str) -> tuple:
    return tuple(g for g in re.split(r"[;\s]+", value or "") if g)


def parse_users_csv(text: str, default_groups=DEFAULT_GROUPS) -> tuple:
    """Parse the bulk-onboarding CSV. Returns ``(specs, errors)``; nothing is created when errors exist.

    One user per line; a header line names the columns (``user,email,first_name,last_name,sudo,groups``,
    only ``user`` and ``email`` required). Blank lines and lines starting with ``#`` are ignored. ``sudo``
    is yes/no (true/false, 1/0); ``groups`` lists groups separated by ``;`` or spaces, and an empty value
    means the default groups.
    """
    specs, errors, header, seen = [], [], None, {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        try:
            cells = [c.strip() for c in next(csv.reader([raw], strict=True))]
        except csv.Error as exc:
            errors.append(f"line {lineno}: {exc}")
            continue
        if header is None:
            header = [CSV_ALIASES.get(k, k) for k in (re.sub(r"[\s-]+", "_", c.lower()) for c in cells)]
            unknown = [h for h in header if h not in CSV_FIELDS]
            missing = [f for f in ("user", "email") if f not in header]
            repeated = sorted({h for h in header if header.count(h) > 1})
            if unknown:
                errors.append(f"line {lineno}: unknown column(s) {', '.join(unknown)}; "
                              f"the columns are {', '.join(CSV_FIELDS)}")
            if missing:
                errors.append(f"line {lineno}: missing column(s) {', '.join(missing)}")
            if repeated:
                errors.append(f"line {lineno}: repeated column(s) {', '.join(repeated)}")
            if unknown or missing or repeated:
                return [], errors
            continue
        if len(cells) > len(header):
            errors.append(f"line {lineno}: {len(cells)} values for {len(header)} columns")
            continue
        row = dict(zip(header, cells + [""] * (len(header) - len(cells))))
        user = row["user"].lower()
        sudo_text = row.get("sudo", "").lower()
        groups = _split_groups(row.get("groups", "")) or tuple(default_groups)
        problems = check_spec(user, row["email"], row.get("first_name"), row.get("last_name"), groups)
        if sudo_text not in _TRUE | _FALSE:
            problems.append(f"sudo must be yes or no, not {row.get('sudo')!r}")
        if user in seen:
            problems.append(f"{user} is already listed on line {seen[user]}")
        if problems:
            errors.append(f"line {lineno}: " + "; ".join(problems))
            continue
        seen[user] = lineno
        specs.append(UserSpec(user=user, email=row["email"], first_name=row.get("first_name") or None,
                              last_name=row.get("last_name") or None, sudo=sudo_text in _TRUE,
                              groups=groups, line=lineno))
    if header is None:
        errors.append("the CSV file is empty: start with a header line such as "
                      "user,email,first_name,last_name,sudo,groups")
    elif not specs and not errors:
        errors.append("the CSV file lists no users")
    return specs, errors


# ---------------------------------------------------------------------------------------------------------
# AWS Secrets Manager (the administrator's own AWS credentials, SigV4)
# ---------------------------------------------------------------------------------------------------------

def _aws_code(exc) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code") or type(exc).__name__)


class Secrets:
    """The secret PAI keeps per EDH user: the token secret `physical-ai/edh/<cluster_id>/<user>` (offboarding)."""

    def __init__(self, settings):
        if not settings.cluster_id:
            raise Failure(EXIT_USAGE, "the EDH cluster id is not set", hint="Set PAI_EDH_CLUSTER or edh.clusterId.")
        try:
            session = _aws_session(settings)
            credentials = session.get_credentials()
        except Exception as exc:  # profile not found, broken AWS configuration
            raise Failure(EXIT_USAGE, f"AWS credentials are not usable ({_aws_code(exc)})",
                          hint="Sign in to AWS (for example `aws sso login`).")
        if credentials is None:
            raise Failure(EXIT_USAGE, "no AWS credentials for AWS Secrets Manager",
                          hint="Sign in to AWS (for example `aws sso login`).")
        try:
            self.sm = session.client("secretsmanager")
        except Exception as exc:  # botocore's NoRegionError: the CLI never guesses a Region
            raise Failure(EXIT_USAGE, f"AWS Secrets Manager is not usable ({_aws_code(exc)})",
                          hint="Set edh.region to the Region of EDH (or AWS_DEFAULT_REGION).")
        self.cluster = settings.cluster_id

    @classmethod
    def optional(cls, settings):
        try:
            return cls(settings)
        except Failure:
            return None

    def token_secret(self, user: str) -> str:
        return f"{SECRET_PREFIX}/{self.cluster}/{user}"

    def _fail(self, action: str, exc) -> Failure:
        return Failure(EXIT_EDH, f"AWS Secrets Manager refused to {action} ({_aws_code(exc)})",
                       hint="Check the AWS credentials and the secretsmanager permissions for physical-ai/edh/*.")

    def exists(self, name: str) -> bool:
        try:
            described = self.sm.describe_secret(SecretId=name)
        except Exception as exc:
            if _aws_code(exc) == "ResourceNotFoundException":
                return False
            raise self._fail(f"describe {name}", exc)
        return not described.get("DeletedDate")

    def delete(self, name: str) -> bool:
        try:
            self.sm.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)
        except Exception as exc:
            if _aws_code(exc) == "ResourceNotFoundException":
                return False
            raise self._fail(f"delete {name}", exc)
        return True


# ---------------------------------------------------------------------------------------------------------
# The administrator's EDH session
# ---------------------------------------------------------------------------------------------------------

class Operator:
    """The EDH administrator's operator-role token, client and the administrator check every command runs first."""

    def __init__(self, inv: Invocation):
        from dataclasses import replace

        from pai.edh.client import EdhAuthError, EdhNotLoggedIn

        self.inv = inv
        settings = inv.settings()
        # The operator token of this computer (`pai edh login --role operator`), else the regular store (for
        # example PAI_EDH_TOKEN in automation); EDH's admin check below decides either way.
        self.store = inv.store(settings, role="operator")
        try:
            record = self.store.find()
            if record is None:
                self.store = inv.store(settings)
                record = self.store.get()
        except EdhNotLoggedIn:
            raise Failure(EXIT_AUTH, "not logged in to EDH as an operator", hint=OPERATOR_HINT)
        self.user = record.user
        self.client = inv.client(settings, self.store)
        # The values remembered with the token fill gaps in the settings (for messages and secret names).
        self.settings = replace(settings, cluster_id=settings.cluster_id or record.cluster_id,
                                endpoint=settings.endpoint or record.endpoint,
                                tls_pin_sha256=settings.tls_pin_sha256 or record.tls_pin_sha256)
        try:
            self.client.request("GET", SUDO_PATH, params={"user": self.user})
        except EdhAuthError as exc:
            if exc.status == 403:
                raise Failure(EXIT_AUTH, f"{self.user} is not an EDH administrator: operator commands need an "
                                         "admin account", hint=OPERATOR_HINT)
            raise Failure(EXIT_AUTH, "the stored token cannot run operator commands (it is not an operator "
                                     "token, or it expired or was revoked)", hint=OPERATOR_HINT)
        inv.absorb(self.store)

    @property
    def cluster(self) -> str:
        return self.settings.cluster_id or "the EDH cluster"

    def exists(self, user: str) -> bool:
        entries = self.client.request("GET", USER_PATH, params={"user": user})
        return bool(entries)

    def tokens_of(self, user: str) -> list:
        items = self.client.request("GET", ADMIN_TOKENS_PATH, params={"user": user}) or []
        return [t for t in items if isinstance(t, dict) and t.get("user", user) == user]

    def revoke_tokens(self, user: str, tokens) -> list:
        from pai.edh.client import EdhError

        revoked = []
        for item in tokens:
            try:
                self.client.request("DELETE", f"{ADMIN_TOKENS_PATH}/{user}/{int(item['id'])}")
                revoked.append(item["id"])
            except EdhError as exc:
                self.inv.warn(f"could not revoke token {item.get('hint')} of {user}: {edh_text(exc)}")
        return revoked

    def add_to_groups(self, user: str, groups) -> tuple:
        from pai.edh.client import EdhError

        added, problems = [], []
        for group in groups:
            try:
                self.client.request("PUT", GROUP_PATH, form={"group": group, "user": user, "action": "add"})
                added.append(group)
            except EdhError as exc:
                problems.append(f"could not add {user} to group {group}: {edh_text(exc)}; add the membership in "
                                "the portal (Admin, Groups) or ask the directory owner")
        return added, problems


# ---------------------------------------------------------------------------------------------------------
# Delivering initial passwords: once on this terminal, or into a new owner-only file
# ---------------------------------------------------------------------------------------------------------

def _inside_repository(path: Path) -> bool:
    """True when ``path`` lies inside the checkout this CLI runs from (a password file must never be committed)."""
    root = REPOSITORY_ROOT
    if not (root / "config.json").is_file():  # an installed copy of pai, not a checkout
        return False
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class PasswordFile:
    """A NEW owner-only file (mode 0600) that receives initial passwords, one ``user,password`` line each.

    For scripts, ``--json`` and many users: the administrator hands each line to its user over a channel the
    organisation trusts for credentials, then deletes the file. It is created with ``O_CREAT | O_EXCL`` (never an
    existing file, never through a symbolic link), only outside this repository, and the CLI keeps no other
    copy of the passwords. A file that receives no password is removed again.
    """

    def __init__(self, path, settings):
        given = Path(os.path.expanduser(str(path)))
        parent = given.parent if str(given.parent) else Path(".")
        if not parent.is_dir():
            raise Failure(EXIT_USAGE, f"--password-file: the directory {parent} does not exist")
        self.path = parent.resolve() / given.name
        if _inside_repository(self.path):
            raise Failure(EXIT_USAGE, f"--password-file {path} is inside this repository, where it could be committed",
                          hint="Write it outside the repository, for example "
                               "--password-file ~/edh-initial-passwords.csv")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.path, flags, 0o600)
        except FileExistsError:
            raise Failure(EXIT_USAGE, f"--password-file {path} already exists; passwords go only into a new file",
                          hint="Choose a new file name, or delete the old file once its passwords are delivered.")
        except OSError as exc:
            raise Failure(EXIT_USAGE, f"--password-file {path}: {exc.strerror or exc}")
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        self._handle = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        self.count = 0
        portal = settings.endpoint or "the EDH portal"
        self._write(f"# Initial EDH passwords for cluster {settings.cluster_id or '-'} ({portal}), created "
                    f"{_when_text(_now())}.\n"
                    "# Give each line to its user over a channel your organisation trusts for credentials, then "
                    "delete this file.\n"
                    "# Each user changes the password at the first portal sign-in (My Account, Change my password).\n"
                    "user,password\n")

    def _write(self, text: str) -> None:
        self._handle.write(text)
        self._handle.flush()
        os.fsync(self._handle.fileno())

    def add(self, user: str, password: str) -> None:
        self._write(f"{user},{password}\n")
        self.count += 1

    def close(self) -> None:
        if self._handle.closed:
            return
        self._handle.close()
        if self.count == 0:
            try:
                self.path.unlink()
            except OSError:
                pass


def _check_delivery(inv: Invocation, password_file) -> None:
    if password_file is None and (inv.json or not _terminal_out()):
        raise Failure(EXIT_USAGE, "the initial password is shown on this terminal only",
                      hint="In scripts and with --json, write it into a new owner-only file instead: "
                           "--password-file <a new file outside this repository>.")


def _show_password(user: str, password: str) -> None:
    # The one place where a secret is shown on purpose: once, on the administrator's terminal (checked before),
    # never through the logs or the JSON output.
    click.echo(f"Initial password of {user} (shown once, not stored): {password}")


def _deliver(out, user: str, password: str, result: dict) -> None:
    """Hand one new password over: into the password file, else onto the terminal."""
    if out is None:
        _show_password(user, password)
        result["password_delivery"] = {"method": "print"}
        return
    try:
        out.add(user, password)
    except OSError as exc:
        result["password_delivery"] = None
        result["warnings"].append(f"the password of {user} could not be written to {out.path} "
                                  f"({exc.strerror or exc}); set a new one with "
                                  f"`pai edh admin user reset-password {user}`")
        return
    result["password_delivery"] = {"method": "file", "path": str(out.path)}


def welcome(settings, user: str) -> list:
    """The steps a new user follows; they contain no secret."""
    portal = settings.endpoint or "https://<EDH portal>"
    who = "each new user" if user == "<user>" else user
    steps = [f"Next steps for {who} (send them; they contain no secret):",
             f"  1. Sign in to {portal} with the initial password from your EDH administrator and change it: My Account, "
             "Change my password.",
             "  2. In a clone of this repository (pip install -e .), sign in once; pai remembers the rest:"]
    if settings.ca_bundle and not settings.tls_pin_sha256:
        steps.append("       export PAI_EDH_CA_BUNDLE=<CA file from your EDH administrator>   (also in your shell profile)")
    command = f"pai edh login --user {user} --endpoint {portal} --cluster-id {settings.cluster_id or '<cluster id>'}"
    if settings.tls_pin_sha256:
        command += f" --tls-pin {settings.tls_pin_sha256}"
    steps.append(f"       {command}")
    steps.append("  3. Create a GPU desktop and open it (no settings needed):")
    steps.append("       pai edh desktop create --name isaac01 --wait")
    steps.append("       pai edh desktop connect isaac01")
    return steps


# ---------------------------------------------------------------------------------------------------------
# admin user add
# ---------------------------------------------------------------------------------------------------------

def _add_one(inv, op: Operator, out, spec: UserSpec, shell: str) -> dict:
    """Create one user; never raises for EDH errors (they become the result's ``failed`` status)."""
    from pai.edh.client import EdhError

    result = {"user": spec.user, "status": None, "sudo": spec.sudo, "groups": [], "password_delivery": None,
              "warnings": []}
    try:
        if op.exists(spec.user):
            result["status"] = "exists"
            result["warnings"].append(f"{spec.user} already exists; nothing was changed "
                                      "(`pai edh admin user reset-password` sets a new password)")
        else:
            _create_one(op, out, spec, shell, result)
    except (EdhError, Failure) as exc:
        result["status"] = "failed"
        result["error"] = (exc if isinstance(exc, Failure) else failure_from_edh(exc)).message
    for message in result["warnings"]:
        inv.warn(message)
    return result


def _create_one(op: Operator, out, spec: UserSpec, shell: str, result: dict) -> None:
    from pai.edh.client import EdhError
    from pai.edh.credentials import register_secret

    password = generate_password(spec.user, spec.first_name, spec.last_name)
    register_secret(password)  # redaction removes it from every later message
    form = {"user": spec.user, "password": password, "email": spec.email, "sudoers": 1 if spec.sudo else 0,
            "shell": shell, "first_name": spec.first_name, "last_name": spec.last_name}
    try:
        op.client.request("POST", USER_PATH, form=form)
    except EdhError as exc:
        text = edh_text(exc)
        if "user created" not in text.lower():  # EDH reports follow-up failures as "User created ..."
            raise
        result["warnings"].append(f"EDH created {spec.user} but reported: {text}")
    finally:
        form = None
    result["status"] = "created"
    _deliver(out, spec.user, password, result)
    password = None
    result["groups"], problems = op.add_to_groups(spec.user, spec.groups)
    result["warnings"] += problems


def _add(inv, name, email, first_name, last_name, sudo, groups, no_group, csv_file, password_file, shell, yes):
    if bool(name) == bool(csv_file):
        raise Failure(EXIT_USAGE, "give either a user NAME or --from-csv FILE")
    if csv_file and (email or first_name or last_name or sudo):
        raise Failure(EXIT_USAGE, "with --from-csv, put email, names and sudo in the CSV columns")
    default_groups = () if no_group else (tuple(groups) or DEFAULT_GROUPS)
    if csv_file:
        specs, errors = parse_users_csv(Path(csv_file).read_text(encoding="utf-8-sig"), default_groups)
        if errors:
            raise Failure(EXIT_USAGE, f"{csv_file}: {len(errors)} problem(s), nothing was created:\n  "
                          + "\n  ".join(errors), data={"errors": errors})
    else:
        user = login_name(name)
        if not email:
            raise Failure(EXIT_USAGE, "--email is required (EDH stores an email address for every user)")
        problems = check_spec(user, email, first_name, last_name, default_groups)
        if problems:
            raise Failure(EXIT_USAGE, "; ".join(problems))
        specs = [UserSpec(user=user, email=email, first_name=first_name, last_name=last_name, sudo=sudo,
                          groups=default_groups)]
    _check_delivery(inv, password_file)
    op = Operator(inv)
    if len(specs) > 1 or any(s.sudo for s in specs):
        admins = [s.user for s in specs if s.sudo]
        inv.confirm(f"Create {len(specs)} EDH user(s) on {op.cluster}"
                    + (f", with administrator rights for {', '.join(admins)}" if admins else "") + "?", yes)
    out = PasswordFile(password_file, op.settings) if password_file else None  # before the first user exists
    try:
        results = [_add_one(inv, op, out, spec, shell) for spec in specs]
    finally:
        if out is not None:
            out.close()
    created = [r for r in results if r["status"] == "created"]
    failed = [r for r in results if r["status"] == "failed"]
    data = {"cluster_id": op.settings.cluster_id, "users": results,
            "password_file": str(out.path) if out is not None and out.count else None}

    def delivered(r):
        delivery = r["password_delivery"]
        if not delivery:
            return "-"
        return "shown above" if delivery["method"] == "print" else "in the password file"

    lines = table(("USER", "RESULT", "GROUPS", "INITIAL PASSWORD"),
                  [(r["user"], r["status"] if r["status"] != "failed" else f"failed: {r.get('error')}",
                    ",".join(r["groups"]) or "-", delivered(r)) for r in results])
    if data["password_file"]:
        lines += ["", f"The initial password(s) are in {data['password_file']} (owner-only). Give each line to its "
                      "user over a channel your organisation trusts for credentials, then delete the file."]
    if len(created) == 1:
        lines += [""] + welcome(op.settings, created[0]["user"])
    elif created:
        lines += [""] + welcome(op.settings, "<user>")
    if failed:
        if not inv.json:
            for line in lines:
                click.echo(line)
        raise Failure(EXIT_EDH, f"{len(failed)} of {len(results)} user(s) could not be created", data=data,
                      hint="Fix the cause and run the same command again (with a new --password-file): existing "
                           "users are skipped.")
    return data, lines


def password_file_option(f):
    return click.option(
        "--password-file", "password_file", type=click.Path(dir_okay=False), default=None, metavar="FILE",
        help="Write the initial password(s) into this NEW owner-only file (mode 0600, outside this repository) "
             "instead of showing them: for scripts, --json and many users. Hand each line to its user, then "
             "delete the file.")(f)


@click.group("user")
def user_group():
    """EDH directory accounts for PAI users (EDH administrators only)."""


@user_group.command("add")
@click.argument("name", required=False)
@click.option("--email", metavar="EMAIL", help="The user's email address (EDH requires one).")
@click.option("--first", "first_name", metavar="NAME", help="Given name (optional).")
@click.option("--last", "last_name", metavar="NAME", help="Family name (optional).")
@click.option("--sudo", is_flag=True, default=False, help="Make the user an EDH administrator.")
@click.option("--group", "groups", multiple=True, metavar="GROUP",
              help="Directory group of the new user (repeatable; default: pai-users).")
@click.option("--no-group", is_flag=True, default=False, help="Do not add the user to any group.")
@click.option("--from-csv", "csv_file", type=click.Path(exists=True, dir_okay=False),
              help="Add every user of a CSV file (columns user,email,first_name,last_name,sudo,groups).")
@password_file_option
@click.option("--shell", default="/bin/bash", show_default=True, help="Login shell of the new user.")
@yes_option
@json_option
@click.pass_context
def add_cmd(ctx, name, email, first_name, last_name, sudo, groups, no_group, csv_file, password_file, shell, yes,
            as_json):
    """Create EDH users with a random initial password, delivered once (never stored).

    \b
    pai edh admin user add alice --email alice@example.com
    pai edh admin user add --from-csv team.csv --password-file ~/edh-initial-passwords.csv
    """
    inv = Invocation(ctx, "admin.user.add", as_json)
    inv.run(lambda: _add(inv, name, email, first_name, last_name, sudo, groups, no_group, csv_file, password_file,
                         shell, yes))


# ---------------------------------------------------------------------------------------------------------
# admin user list, remove, reset-password
# ---------------------------------------------------------------------------------------------------------

def _list(inv, query):
    op = Operator(inv)
    if query is not None:
        query = query.strip()
        if len(query) < 2:
            raise Failure(EXIT_USAGE, "--query needs at least 2 characters")
        items = op.client.request("GET", USERS_PATH, params={"q": query}) or []
        rows = [{"user": i.get("username"), "display_name": i.get("display_name")}
                for i in items if isinstance(i, dict)]
    else:
        message = op.client.request("GET", USERS_PATH) or {}
        rows = [{"user": u} for u in sorted(message)] if isinstance(message, dict) else []
    data = {"cluster_id": op.settings.cluster_id, "users": rows, "count": len(rows)}
    if not rows:
        return data, ["No users found."]
    if query is not None:
        return data, table(("USER", "NAME"), [(r["user"], r["display_name"] or "") for r in rows])
    return data, table(("USER",), [(r["user"],) for r in rows]) + [f"{len(rows)} user(s)"]


@user_group.command("list")
@click.option("--query", "-q", default=None, metavar="TEXT", help="Search names (at least 2 characters).")
@json_option
@click.pass_context
def list_cmd(ctx, query, as_json):
    """List the EDH directory users (user names only)."""
    inv = Invocation(ctx, "admin.user.list", as_json)
    inv.run(lambda: _list(inv, query))


def _remove(inv, name, keep_secrets, yes):
    from pai.edh.client import EdhAuthError

    user = login_name(name)
    op = Operator(inv)
    if user == op.user:
        raise Failure(EXIT_USAGE, "you cannot remove your own account")
    exists = op.exists(user)
    tokens = op.tokens_of(user)
    vault = None if keep_secrets else Secrets.optional(op.settings)
    stored = []
    if vault is not None:
        try:
            stored = [n for n in (vault.token_secret(user),) if vault.exists(n)]
        except Failure as exc:
            inv.warn(f"the token secret of {user} was not checked: {exc.message}")
            vault = None
    if not (exists or tokens or stored):
        raise Failure(EXIT_NOT_FOUND, f"there is no EDH user {user}, and no API token or stored secret for it")
    plan = ([f"revoke {len(tokens)} EDH API token(s) of {user}"] if tokens else []) \
        + ([f"delete the directory account {user} (EDH moves its home directory to a backup folder)"]
           if exists else []) \
        + [f"delete the AWS Secrets Manager secret {s}" for s in stored]
    inv.confirm(f"Remove EDH user {user} from {op.cluster}? This will:\n  - " + "\n  - ".join(plan) + "\nContinue?",
                yes)
    revoked = op.revoke_tokens(user, tokens)
    deleted = False
    if exists:
        try:
            op.client.request("DELETE", USER_PATH, form={"user": user})
            deleted = True
        except EdhAuthError as exc:
            if exc.status != 403:
                raise
            inv.warn(f"EDH did not delete {user}: {edh_text(exc)} Delete the account in the directory itself; "
                     "its EDH API tokens are revoked.")
    removed = [s for s in stored if vault.delete(s)]
    if not keep_secrets and vault is None:
        inv.warn(f"no AWS credentials, so the token secret of {user} was not checked; delete it if it exists: "
                 f"{SECRET_PREFIX}/{op.settings.cluster_id}/{user}")
    data = {"user": user, "user_deleted": deleted, "revoked_token_ids": revoked, "secrets_deleted": removed}
    lines = [f"Removed {user}: " + ", ".join(
        part for part in ((f"{len(revoked)} API token(s) revoked" if revoked else ""),
                          ("directory account deleted" if deleted else ""),
                          (f"{len(removed)} secret(s) deleted" if removed else "")) if part) + ".",
             "Also delete the user's desktops in the portal (Admin, Virtual Desktops) and remove the user from "
             "Batch allow-lists, if you use them."]
    return data, lines


@user_group.command("remove")
@click.argument("name")
@click.option("--keep-secrets", is_flag=True, default=False,
              help="Keep the user's token secret in AWS Secrets Manager.")
@yes_option
@json_option
@click.pass_context
def remove_cmd(ctx, name, keep_secrets, yes, as_json):
    """Offboard a user: revoke their API tokens, delete the account and their token secret."""
    inv = Invocation(ctx, "admin.user.remove", as_json)
    inv.run(lambda: _remove(inv, name, keep_secrets, yes))


def _reset(inv, name, password_file, revoke_tokens, yes):
    from pai.edh.client import EdhError
    from pai.edh.credentials import register_secret

    user = login_name(name)
    _check_delivery(inv, password_file)
    op = Operator(inv)
    if not op.exists(user):
        raise Failure(EXIT_NOT_FOUND, f"there is no EDH user {user}")
    effect = (f"all API tokens of {user} are revoked" if revoke_tokens
              else "existing API tokens stay valid (add --revoke-tokens to revoke them)")
    inv.confirm(f"Reset the EDH password of {user}? The current password stops working; {effect}.", yes)
    out = PasswordFile(password_file, op.settings) if password_file else None
    result = {"warnings": []}
    try:
        password = generate_password(user)
        register_secret(password)
        op.client.request("POST", RESET_PATH, form={"user": user, "password": password})
        _deliver(out, user, password, result)
        password = None
    except EdhError:
        password = None
        raise
    finally:
        if out is not None:
            out.close()
    for message in result["warnings"]:
        inv.warn(message)
    revoked = op.revoke_tokens(user, op.tokens_of(user)) if revoke_tokens else []
    data = {"user": user, "password_delivery": result.get("password_delivery"), "revoked_token_ids": revoked}
    lines = [f"Reset the password of {user}" + (f" and revoked {len(revoked)} API token(s)" if revoked else "") + "."]
    if out is not None and out.count:
        lines.append(f"The new password is in {out.path} (owner-only); give it to {user}, then delete the file.")
    lines.append(f"Ask {user} to sign in to the portal with it and change it (My Account, Change my password).")
    return data, lines


@user_group.command("reset-password")
@click.argument("name")
@password_file_option
@click.option("--revoke-tokens", is_flag=True, default=False,
              help="Also revoke all of the user's API tokens (for example after a suspected compromise).")
@yes_option
@json_option
@click.pass_context
def reset_cmd(ctx, name, password_file, revoke_tokens, yes, as_json):
    """Set a new random password for a user, delivered once (never stored)."""
    inv = Invocation(ctx, "admin.user.reset-password", as_json)
    inv.run(lambda: _reset(inv, name, password_file, revoke_tokens, yes))


def register(group: click.Group) -> None:
    """Add `admin user` to the `pai edh` group, reusing an `admin` group that another module created."""
    admin = group.commands.get("admin") if isinstance(group, click.Group) else None
    if not isinstance(admin, click.Group):
        admin = click.Group(name="admin", help="Administrator commands: the one-time setup, TLS pins, EDH users "
                                               "and software stacks (admin rights on EDH or AWS).")
        group.add_command(admin)
    admin.add_command(user_group)
