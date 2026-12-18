"""`pai edh share`: let another EDH user see or use one of your running desktops.

Commands: profiles, list, grant, revoke, link (EDH's DCV session sharing).

What the CLI checks before it calls EDH
    * ``grant`` shares only a desktop from your own desktop list, and never names
      a session owner: EDH records you as the owner.
    * ``revoke`` acts only on shares of your own desktops or shares you received.
    * ``link`` works only for shares you received (you are the guest).
    * The guest's connection credential that EDH returns with a new share, and
      the credential inside a share link, are never printed (``link --show-url``
      prints the link on request, for opening on another device).

Changes go through a one-time portal sign-in
    EDH 26.11.0 takes the user of its sharing changes (create, revoke, link) from
    a signed-in portal session, not from the API token, and refuses token callers.
    So after the checks above (made with your token), ``grant``, ``revoke`` and
    ``link`` ask for your EDH password once and sign in as ``pai edh login``
    does (``POST /auth``, then the first portal page), make that one change on
    the session, and end the session (``GET /ping``). The password and the
    session cookie stay in memory only and are never stored or printed. With
    ``--portal`` the CLI instead opens the portal's desktop page, where you make
    the change in the browser; it then handles no credential at all. Listing
    shares and profiles works with the token alone.
"""

from __future__ import annotations

import re
import webbrowser
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import click

from pai.edh import cmd_login as _login
from pai.edh.client import error_from_response
from pai.edh.cmd_desktop import (
    EXIT_AUTH, EXIT_CONFLICT, EXIT_EDH, EXIT_NOT_FOUND, EXIT_USAGE, USER_RE,
    EdhError, Exit, Run, edh_message, exit_from_edh, json_option, list_desktops,
    parse_duration, resolve_desktop, table, uuid_option, yes_option,
)

P_PROFILES = "/api/dcv/session_sharing/profiles"
P_GRANTS = "/api/dcv/session_sharing/grants"
P_LINK = "/api/dcv/session_sharing/link"
P_USERS = "/api/dcv/session_sharing/users/search"

GRANT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
# EDH's refusals (HTTP 403) when the caller is neither the owner nor the guest (or has no portal session).
PORTAL_ONLY_RE = re.compile(r"only the session owner|not authorized for this grant", re.IGNORECASE)
REFUSAL_HINTS = (
    (re.compile(r"disabled for this session's VDI profile", re.IGNORECASE),
     "The desktop's software stack does not allow sharing; ask an EDH administrator."),
    (re.compile(r"shared project|project membership", re.IGNORECASE),
     "This desktop can be shared only with users in one of your EDH projects; ask an EDH administrator."),
    (re.compile(r"disabled cluster-wide", re.IGNORECASE),
     "Session sharing is turned off for this EDH cluster; ask an EDH administrator."),
    (re.compile(r"link sharing is not enabled", re.IGNORECASE),
     "Link sharing is off for this cluster (an EDH administrator decides); open the share from Shared with me"
     " in the portal instead."),
)
MIN_SHARE_SECONDS = 15 * 60
MAX_SHARE_SECONDS = 8 * 3600
QUARTER_HOUR = 15 * 60
DEFAULT_PROFILE = "View Only"

GRANT_FIELDS = (
    ("grant_id", "pk"), ("owner", "owner_username"), ("guest", "guest_username"),
    ("profile", "profile_name"), ("profile_id", "profile_id"), ("unsupervised", "unsupervised"),
    ("status", "status"), ("expires_at", "expires_at"), ("created_at", "created_at"),
    ("created_by", "created_by"), ("actor_role", "actor_role"), ("revoked_at", "revoked_at"),
    ("last_connected_at", "last_connected_at"), ("connect_count", "connect_count"),
)

_open_browser = webbrowser.open  # replaced in tests


def _portal_session(settings):  # replaced in tests
    return _login.PortalSession(settings)


def _origin(run):
    """The verified origin of the token calls (configured, or remembered with the stored token)."""
    origin = getattr(run.client, "origin_settings", None)
    return origin() if callable(origin) else run.settings


def _portal(run) -> str:
    try:
        endpoint = getattr(_origin(run), "endpoint", None)
    except Exception:  # noqa: BLE001 - only used in hints
        endpoint = None
    return str(endpoint or getattr(run.settings, "endpoint", "") or "").rstrip("/")


def portal_hint(run) -> str:
    return (f"Make the change in the portal instead: open {_portal(run)}/virtual_desktops and use Share on the "
            "desktop (or Shared with me), or run the command again with --portal.")


def portal_option(f):
    return click.option("--portal", "in_portal", is_flag=True, default=False,
                        help="Open the portal's desktop page and make the change there (no password prompt).")(f)


def session_change(run, method, path, action, body=None, data=None):
    """Make one sharing change on a one-time portal session, as the signed-in user.

    EDH 26.11.0 takes the user of sharing changes from the portal session, not from the API token. The CLI asks
    for the user's EDH password (hidden prompt), signs in (``POST /auth``, then the first portal page), sends the
    one call and ends the session (``GET /ping``). The password and the session cookie live in memory only.
    The connection is the token calls' verified origin (TLS checked before any byte is sent).
    """
    if not _login._interactive():
        raise Exit(EXIT_USAGE, f"to {action} a share, EDH needs your portal sign-in: run the command in a terminal, "
                               "where it asks for your EDH password once", hint=portal_hint(run), data=data)
    user = run.user
    session = _portal_session(_origin(run))
    run.note(f"EDH takes sharing changes only from a portal sign-in: signing in as {user} for this one change.")
    try:
        session.check()
        session.authenticate(user, _login._read_password, run)
        session.open_api_access()
        reply = session.request(method, path, body=body)
    except _login.Failure as exc:
        raise Exit(exc.code, exc.message, hint=exc.hint, data=data, edh_status=exc.edh_status) from None
    finally:
        session.close()
    payload = reply.json()
    if 200 <= reply.status < 300 and isinstance(payload, dict) and payload.get("success") is True:
        return payload.get("message")
    if 200 <= reply.status < 300:
        raise Exit(EXIT_EDH, f"EDH did not confirm the {action} (HTTP {reply.status})", data=data)
    raise _refused(run, error_from_response(reply.status, payload, payload is not None), action, data)


def open_portal(run, what, data):
    """--portal: open the portal's desktop page for a change the user makes there."""
    url = f"{_portal(run)}/virtual_desktops"
    data = dict(data or {}, portal_url=url, opened=False)
    if not run.json and _login._interactive():
        _open_browser(url)
        data["opened"] = True
    return data, [f"{what} in the EDH portal: {url}" + ("" if data["opened"] else " (open it in your browser)")]


def project_grant(raw, desktop=None) -> dict:
    out = {}
    for key, source in GRANT_FIELDS:
        value = raw.get(source)
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value
    perms = raw.get("permissions")
    out["permissions"] = [p for p in perms if isinstance(p, str)] if isinstance(perms, list) else []
    if desktop:
        out["desktop"] = desktop
    return out


def project_profile(raw) -> dict:
    perms = raw.get("permissions")
    return {"id": raw.get("pk"), "name": raw.get("profile_name"),
            "permissions": [p for p in perms if isinstance(p, str)] if isinstance(perms, list) else [],
            "is_default": bool(raw.get("is_default")), "enabled": raw.get("enabled", True) is not False}


def sharing_profiles(run) -> list:
    message = run.client.request("GET", P_PROFILES)
    if not isinstance(message, list):
        raise Exit(EXIT_EDH, "unexpected reply from EDH's sharing profiles")
    return [p for p in message if isinstance(p, dict) and p.get("enabled", True) is not False]


def choose_profile(profiles, wanted):
    """Match a profile by id, by name (any case) or by a slug such as view-only."""
    wanted = (wanted or DEFAULT_PROFILE).strip()

    def slug(text):
        return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")

    for profile in profiles:
        if wanted == profile.get("pk") or slug(wanted) == slug(profile.get("profile_name", "")):
            return profile
    names = ", ".join(slug(p.get("profile_name", "")) for p in profiles)
    raise Exit(EXIT_NOT_FOUND, f"no sharing profile {wanted!r}", hint=f"Profiles: {names}" if names else None)


def share_expiry(seconds, now=None) -> str:
    """now + seconds, rounded up to the next quarter hour, ISO 8601 UTC (as the portal sends it)."""
    now = now or datetime.now(timezone.utc)
    epoch = int((now + timedelta(seconds=seconds)).timestamp())
    rounded = -(-epoch // QUARTER_HOUR) * QUARTER_HOUR
    return datetime.fromtimestamp(rounded, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def broker_session(raw):
    value = raw.get("broker_session_id")
    return value if isinstance(value, str) and value else None


def grants_for_session(run, session_id) -> list:
    message = run.client.request("GET", P_GRANTS, params={"session_id": session_id, "status": "ACTIVE"})
    return [g for g in message if isinstance(g, dict)] if isinstance(message, list) else []


def grants_for_me(run) -> list:
    """Shares you received. EDH's shared_to_me endpoint needs a portal session, so filter by guest."""
    message = run.client.request("GET", P_GRANTS, params={"guest_username": run.user, "status": "ACTIVE"})
    return [g for g in message if isinstance(g, dict)] if isinstance(message, list) else []


def grants_by_me(run, desktops) -> list:
    """(grant, desktop name) for every active share of your own desktops."""
    out = []
    for raw in desktops.values():
        session_id = broker_session(raw)
        if not session_id or raw.get("active_grants_count") == 0:
            continue
        for grant in grants_for_session(run, session_id):
            if grant.get("session_id") == session_id:
                out.append((grant, raw.get("session_name")))
    return out


def find_my_grant(run, grant_id, guest_only=False):
    """('guest'|'owner', grant, desktop name) for a share you received or a share of your desktop."""
    if not GRANT_ID_RE.fullmatch(grant_id or ""):
        raise Exit(EXIT_USAGE, f"{grant_id!r} is not a share id")
    for grant in grants_for_me(run):
        if grant.get("pk") == grant_id:
            return "guest", grant, None
    if not guest_only:
        for grant, name in grants_by_me(run, list_desktops(run)):
            if grant.get("pk") == grant_id:
                return "owner", grant, name
    raise Exit(EXIT_NOT_FOUND, f"share {grant_id} is not one of your active shares",
               hint="See `pai edh share list`. The CLI acts only on shares of your desktops or shares you received.")


def _refused(run, exc, action, data=None) -> Exit:
    """EDH refused a sharing change the CLI already authorized locally (owner or guest checks)."""
    status = getattr(exc, "status", None)
    mapped = exit_from_edh(exc, stage=action, data=data)
    if status == 403:
        mapped.code = EXIT_AUTH
        mapped.message = f"EDH refused to {action} the share: {mapped.message}"
        specific = [hint for rx, hint in REFUSAL_HINTS if rx.search(mapped.message)]
        mapped.hint = portal_hint(run) if PORTAL_ONLY_RE.search(mapped.message) or not specific else specific[0]
    elif status == 409:
        mapped.code = EXIT_CONFLICT
        mapped.hint = "Revoke the existing share first (pai edh share list shows it), then share again."
    elif status == 503:
        mapped.code = EXIT_EDH
        mapped.hint = "Session sharing is not enabled on this EDH cluster; ask an EDH administrator."
    return mapped


@click.group(name="share")
def share():
    """Share a running desktop with another EDH user (view or collaborate).

    \b
    pai edh share grant isaac01 --to asmith              View Only for 1 h
    pai edh share grant isaac01 --to asmith --profile collaborate --for 2h
    pai edh share list
    pai edh share revoke SHARE_ID
    grant, revoke and link ask for your EDH password once (EDH takes sharing changes only from a portal
    sign-in; nothing is stored). --portal opens the portal page instead.
    """


def register(group: click.Group) -> None:
    """Register `share` on the `pai edh` group."""
    group.add_command(share)


@share.command(name="profiles")
@json_option
@click.pass_context
def profiles_cmd(ctx, as_json):
    """List the permission profiles a share can use."""
    run = Run(ctx, "share.profiles", as_json)

    def body():
        profiles = [project_profile(p) for p in sharing_profiles(run)]
        rows = [(p["name"], p["id"], " ".join(p["permissions"])) for p in profiles]
        return {"profiles": profiles}, table(("PROFILE", "ID", "PERMISSIONS"), rows)

    run.execute(body)


@share.command(name="list")
@click.argument("name", required=False)
@uuid_option
@click.option("--with-me", is_flag=True, help="Only shares you received.")
@json_option
@click.pass_context
def list_cmd(ctx, name, uuid, with_me, as_json):
    """List shares of your desktops and shares you received."""
    run = Run(ctx, "share.list", as_json)

    def body():
        by_me, with_me_items = [], []
        if not with_me:
            desktops = list_desktops(run)
            if name or uuid:
                raw = resolve_desktop(run, name, uuid, desktops)
                desktops = {raw["session_uuid"]: raw}
            by_me = [project_grant(g, desktop=n) for g, n in grants_by_me(run, desktops)]
        if with_me or not (name or uuid):
            with_me_items = [project_grant(g) for g in grants_for_me(run)]
        lines = []
        if not with_me:
            rows = [(g["grant_id"], g.get("desktop"), g["guest"], g["profile"], g["expires_at"]) for g in by_me]
            lines += ["Shared by you:"] + (table(("SHARE", "DESKTOP", "GUEST", "PROFILE", "EXPIRES"), rows)
                                            if rows else ["  none"])
        if with_me or not (name or uuid):
            rows = [(g["grant_id"], g["owner"], g["profile"], g["expires_at"]) for g in with_me_items]
            lines += ["Shared with you:"] + (table(("SHARE", "OWNER", "PROFILE", "EXPIRES"), rows)
                                              if rows else ["  none"])
        return {"shared_by_me": by_me, "shared_with_me": with_me_items}, lines

    run.execute(body)


@share.command(name="grant")
@click.argument("name", required=False)
@uuid_option
@click.option("--to", "guest", required=True, metavar="USER", help="EDH user name of the guest.")
@click.option("--profile", default=None, help="view-only (default), collaborate, full-control, or a profile id.")
@click.option("--for", "duration", default="1h", show_default=True, help="How long the share lasts (15m to 8h).")
@click.option("--unsupervised", is_flag=True, help="Let the guest stay connected while you are not.")
@portal_option
@yes_option
@json_option
@click.pass_context
def grant_cmd(ctx, name, uuid, guest, profile, duration, unsupervised, in_portal, yes, as_json):
    """Share one of your running desktops with another user.

    EDH accepts the change only from a portal sign-in, so the CLI asks for your EDH password once (never
    stored); --portal opens the portal page instead.
    """
    run = Run(ctx, "share.grant", as_json)

    def body():
        seconds = parse_duration(duration, "--for")
        if not MIN_SHARE_SECONDS <= seconds <= MAX_SHARE_SECONDS:
            raise Exit(EXIT_USAGE, "--for must be between 15m and 8h")
        if not USER_RE.fullmatch(guest or ""):
            raise Exit(EXIT_USAGE, f"{guest!r} is not a valid EDH user name")
        me = run.user
        if guest.lower() == me.lower():
            raise Exit(EXIT_USAGE, "you cannot share a desktop with yourself")
        raw = resolve_desktop(run, name, uuid)  # your own desktops only
        label = raw.get("session_name")
        if raw.get("sharing_enabled") is False:
            raise Exit(EXIT_USAGE, f"session sharing is not available for {label} on this cluster",
                       hint="It needs DCV high-scale mode with sharing turned on by an EDH administrator.")
        session_id = broker_session(raw)
        if not session_id:
            raise Exit(EXIT_CONFLICT, f"{label} must be running to be shared",
                       hint=f"pai edh desktop start {label} --wait")
        chosen = choose_profile(sharing_profiles(run), profile)
        if len(guest) >= 2:
            try:
                found = run.client.request("GET", P_USERS, params={"q": guest, "exclude": me})
            except EdhError as exc:
                run.warn(f"could not check that {guest} exists: {edh_message(exc)}")
            else:
                if isinstance(found, list) and not any(
                        isinstance(u, dict) and str(u.get("username", "")).lower() == guest.lower() for u in found):
                    raise Exit(EXIT_NOT_FOUND, f"EDH has no user named {guest!r}")
        expires = share_expiry(seconds)
        perms = " ".join(p for p in chosen.get("permissions", []) if isinstance(p, str))
        run.note(f"Share {label} with {guest}: profile {chosen.get('profile_name')} ({perms}), until {expires},"
                 + (" also while you are not connected." if unsupervised else " only while you are connected."))
        if "builtin" in (chosen.get("permissions") or []):
            run.warn(f"{chosen.get('profile_name')} lets {guest} do everything you can do in the desktop")
        data = {"desktop": {"name": label, "uuid": raw.get("session_uuid")}, "guest": guest,
                "profile": chosen.get("profile_name"), "expires_at": expires}
        if in_portal:
            return open_portal(run, f"Share {label} with {guest} (profile {chosen.get('profile_name')}): use Share "
                                    "on the desktop", data)
        run.confirm(f"Share {label} with {guest}?", yes)
        payload = {"session_id": session_id, "guest_username": guest, "profile_id": chosen.get("pk"),
                   "expires_at": expires, "unsupervised": bool(unsupervised)}
        created = session_change(run, "POST", P_GRANTS, "create", body=payload, data=data)
        grant = project_grant(created if isinstance(created, dict) else {}, desktop=label)
        return grant, [f"Shared {label} with {guest} until {expires} (share {grant.get('grant_id')}).",
                       f"{guest} connects from Shared with me in the EDH portal."]

    run.execute(body)


@share.command(name="revoke")
@click.argument("grant_id", metavar="SHARE_ID")
@portal_option
@yes_option
@json_option
@click.pass_context
def revoke_cmd(ctx, grant_id, in_portal, yes, as_json):
    """End a share of your desktop, or one you received (asks for your EDH password once)."""
    run = Run(ctx, "share.revoke", as_json)

    def body():
        role, grant, desktop_name = find_my_grant(run, grant_id)
        view = project_grant(grant, desktop=desktop_name)
        who = f"{view['guest']} on {desktop_name}" if role == "owner" else f"{view['owner']}'s desktop"
        if in_portal:
            where = f"use Share on {desktop_name}" if role == "owner" else "use Shared with me"
            return open_portal(run, f"Revoke share {grant_id} ({who}): {where}", {"share": view, "role": role})
        run.confirm(f"Revoke share {grant_id} ({who})?", yes)
        session_change(run, "DELETE", f"{P_GRANTS}/{grant_id}", "revoke", data={"share": view})
        return {"share": view, "role": role, "revoked": True}, [f"Revoked share {grant_id} ({who})."]

    run.execute(body)


@share.command(name="link")
@click.argument("grant_id", metavar="SHARE_ID")
@click.option("--show-url", is_flag=True, help="Print the link instead of opening it (it holds a credential).")
@portal_option
@json_option
@click.pass_context
def link_cmd(ctx, grant_id, show_url, in_portal, as_json):
    """Open a share you received in the browser (needs EDH's link sharing mode; asks for your EDH password)."""
    run = Run(ctx, "share.link", as_json)

    def body():
        _, grant, _ = find_my_grant(run, grant_id, guest_only=True)
        if in_portal:
            return open_portal(run, f"Open share {grant_id} from {grant.get('owner_username')}: use Shared with me",
                               {"share": project_grant(grant)})
        message = session_change(run, "POST", P_LINK, "link", body={"grant_id": grant_id})
        url = message.get("dcv_url") if isinstance(message, dict) else None
        parsed = urlparse(url or "")
        if parsed.scheme != "https" or not parsed.hostname:
            raise Exit(EXIT_EDH, "EDH did not return an https share link")
        data = {"share": project_grant(grant), "host": parsed.hostname}
        if show_url:
            run.warn("the link holds a connection credential for you; do not paste it into chats or tickets")
            data["url"] = url
            if not run.json:
                click.echo(url)  # deliberately unredacted: the user asked for the link
            return data, []
        run.note("Opening the share in your browser; the link stays in the browser history for a few hours.")
        _open_browser(url)
        data["opened"] = True
        return data, [f"Opened the share from {grant.get('owner_username')} on {parsed.hostname}."]

    run.execute(body)
