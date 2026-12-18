"""`pai edh admin stack`: PAI GPU software stacks in EDH and the PAI GPU profile (EDH admins only).

These commands are optional. Engineers of a team without an EDH admin create their desktops on EDH's default
Ubuntu 24.04 x86_64 stack, whose default VDI profile already allows the g6e and g7 families. A team with an
EDH admin uses these commands to offer curated stacks: EDH's base image or a PAI-baked image, bound to a
profile that lists exact GPU sizes.

create, the one easy entry point
    Creates or updates, in one idempotent step, an EDH software stack and the PAI GPU VDI profile it uses
    (``pai-gpu`` by default), and binds the stack to that profile. The stack comes

    * ``--from-image latest|AMI_ID``: from a PAI-baked desktop image (tag ``pai:stack``; Ubuntu 24.04, x86_64,
      private, in this account); ``latest`` is the newest available one;
    * ``--from-base ubuntu2404``: from EDH's own Ubuntu 24.04 x86_64 base image, as EDH's installer registered
      it in its default stacks (else EDH's ``CustomAMIMap``), for early tests without PAI software.

    The profile lists exact instance sizes only. By default these are the sizes of the ``g6e`` and ``g7``
    families with exactly one whole NVIDIA GPU; ``--families`` chooses the families, ``--multi-gpu`` adds the
    multi-GPU sizes and ``--instance-types`` names exact sizes instead. Every size is checked against the
    cluster's allow and deny lists (``DCVAllowedInstances`` and ``DCVDeniedInstances`` under
    ``/edh/<cluster_id>/configuration`` in SSM, else the allow list of EDH's default profile), the Region's
    offerings (EC2, with your AWS credentials when available) and the stack's architecture. The allowed
    subnets default to EDH's private subnets (``--subnets`` sets them). An existing profile keeps every value
    that no option names; ``--families``, ``--multi-gpu`` or ``--instance-types`` recompute its sizes. When
    nothing differs nothing is written; ``--dry-run`` prints the plan with the exact EDH API payloads.

register, rollover, retire, status
    The version-catalog commands: ``register`` creates the stack (and a missing profile; the stack
    ``pai-isaacsim6`` uses the PAI GPU profile ``pai-gpu``, whose sizes ``register`` selects as ``create`` does)
    for a baked image,
    ``rollover`` points a stack at a new AMI or, with ``--rollback``, back at N-1, ``retire`` deactivates a
    stack (``--with-profile`` also its profile when nothing else uses it) and ``status`` compares EDH with the
    catalog (read-only). ``register``, ``rollover`` and ``retire`` are dry runs unless ``--execute`` is given.

EDH 26.11.0 behaviour these commands follow
    * A software stack names exactly one VDI profile (``virtual_desktop_profile_id``); a profile serves any
      number of stacks. A desktop's instance type must be in the profile's list for the stack's architecture
      (EDH derives that list from the profile's sizes or patterns whenever the profile is stored), its root
      volume at most the profile's maximum and its subnet one of the profile's subnets. A desktop created
      without a subnet gets a random one of EDH's private subnets, so a profile that lists only some of them
      refuses some of those desktops.
    * Hardware profiles are separate objects (USB device allow lists, bound to a stack or a project); they do
      not choose instance types. These commands never create or change them, and keep a stack's binding.
    * ``PUT`` on a stack resets every optional field it is not sent (description, hardware profile, volume
      acceleration, tenancy), so an update reads the stack and sends all current values with the changes
      (GET-merge-PUT); the thumbnail is kept. ``stack_name`` and ``share_scope`` are fixed by the ``POST``,
      and the ``POST`` cannot bind a hardware profile. EDH raises a stack's root size to the image's root
      volume unless it is 0 (EDH's cluster minimum).
    * ``PUT`` on a profile requires and replaces ``pattern_allowed_instance_types``, ``allowed_subnet_ids``,
      ``max_root_size`` and ``description``; its name cannot change. EDH accepts only subnets of its
      ``PrivateSubnets`` key.
    * EDH itself does not apply ``DCVDeniedInstances`` to profiles; ``create`` does.
    * Names are unique among active stacks and among active profiles; ``DELETE`` only deactivates.

Who may run them
    An EDH admin (for example whoever did the one-time setup), with their OWN admin token (``pai edh login
    --user <admin> --role operator``, or ``PAI_EDH_USER`` + ``PAI_EDH_TOKEN``) and AWS credentials. Before
    anything is written, EDH must accept the token for its admin-only catalog and confirm the user's admin
    (sudo) flag; a regular user's token is refused before any write. PAI automation never holds an admin token.

AWS calls (your own credentials, SigV4)
    Reads: ``ec2:DescribeImages``, ``ec2:DescribeInstanceTypes``, ``ec2:DescribeInstanceTypeOfferings``,
    ``sts:GetCallerIdentity`` and ``ssm:GetParameters`` on ``/edh/<cluster_id>/configuration/*``. The only
    writes are the version catalog ``/physical-ai/edh/images/<stack>`` (``ssm:GetParameter`` and
    ``ssm:PutParameter``), which keeps N (the AMI on the stack) and N-1 (the rollback target). A ``pending``
    marker is written before EDH is changed (which also proves the catalog can be written), the final versions
    afterwards; re-running a command converges both sides. ``create --from-base`` also runs without AWS
    credentials or without an AWS Region: it then reads the cluster's allow list, private subnets and base
    image through EDH's API, uses AWS's published GPU sizes of the g6e and g7 families and EDH's own instance
    list for the Region, skips the deny list and the catalog, and says so. The AWS Region is EDH's:
    ``edh.region``, else the AWS environment or profile; it is never guessed.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import re

import click

from pai.edh.cmd_image import (
    AMI_RE,
    CATALOG_PREFIX,
    EXIT_AUTH,
    EXIT_CONFLICT,
    EXIT_EDH,
    EXIT_NOT_FOUND,
    EXIT_TRANSPORT,
    EXIT_USAGE,
    Exit,
    Invocation,
    _describe_pai_images,
    _iso,
    catalog_entry,
    catalog_parameter,
    client_error_code,
    json_option,
    new_catalog,
    read_catalog,
    read_catalogs,
    roll_catalog,
    table,
    tag_dict,
    write_catalog,
)
from pai.edh.config import DEFAULT_SOFTWARE_STACK

STACKS_PATH = "/api/dcv/virtual_desktops/software_stacks"
PROFILES_PATH = "/api/dcv/virtual_desktops/profiles"
SUDO_PATH = "/api/ldap/sudo"

# The token scope these commands need. The admin role's scope document (pai/edh/scopes/operator.json, used
# by `pai edh login --role operator`) contains all of it; `pai edh admin stack scope` prints it for admins
# who create a token by hand on the portal's "My API Tokens" page.
ADMIN_STACK_SCOPE = {
    "allow": {
        "/api/user/tokens": ["GET"],
        "/api/ldap/sudo": ["GET"],
        STACKS_PATH: ["GET", "POST", "PUT", "DELETE"],
        PROFILES_PATH: ["GET", "POST", "PUT", "DELETE"],
    },
    "deny": {
        "/api/user/tokens": ["POST"],
        "/api/user/api_key": ["*"],
        "/api/user/run_command": ["*"],
    },
}

# `create` and `register`: GPU stacks are Ubuntu 24.04 x86_64 (EDH's ubuntu2404 base, which every PAI image builds
# on), and the PAI GPU profile lists the exact single-GPU sizes of the families below.
DEFAULT_GPU_PROFILE = "pai-gpu"
DEFAULT_GPU_FAMILIES = ("g6e", "g7")

# Catalog values for the PAI stacks of `register` (share scope is fixed at creation; profiles list exact sizes).
# A profile with "families" gets the single-GPU sizes of those families that pass the same checks as in `create`
# (the cluster's allow and deny lists, the Region, the architecture), plus its fixed "types".
KNOWN_STACKS = {
    "pai-isaacsim6": {"profile": DEFAULT_GPU_PROFILE, "share_scope": "project"},
    "pai-isaacsim6-lite": {"profile": "pai-gpu-lite", "share_scope": "project"},
    "pai-isaacsim6-candidate": {"profile": "pai-gpu-candidate", "share_scope": "none"},
}
KNOWN_PROFILES = {
    DEFAULT_GPU_PROFILE: {"families": DEFAULT_GPU_FAMILIES, "types": [], "with_config_types": True,
                          "description": "PAI GPU desktops, one NVIDIA GPU"},
    "pai-gpu-lite": {"types": ["g6.4xlarge", "g6.8xlarge"], "with_config_types": False,
                     "description": "PAI lite desktops, one NVIDIA L4 GPU"},
    "pai-gpu-candidate": {"families": DEFAULT_GPU_FAMILIES, "types": ["g6.4xlarge", "g6.8xlarge"],
                          "with_config_types": True,
                          "description": "PAI image tests only (candidate stacks), every user size"},
    # The earlier g6e-only profile: used only when --profile names it.
    "pai-gpu-g6e": {"types": ["g6e.2xlarge", "g6e.4xlarge", "g6e.8xlarge"], "with_config_types": True,
                    "description": "PAI Isaac Sim 6.x desktops, one NVIDIA L40S GPU"},
}
DEFAULT_STACK = DEFAULT_SOFTWARE_STACK  # the default --stack of register and rollover (the PAI image stack)
DEFAULT_PROFILE = DEFAULT_GPU_PROFILE
DEFAULT_ROOT_SIZE = 512
DEFAULT_MAX_ROOT_SIZE = 1000
DEFAULT_BASE_OS = "ubuntu2404"
LINUX_BASE_OS = ("ubuntu2404", "ubuntu2204", "amazonlinux2023", "amazonlinux2", "rhel8", "rhel9", "rocky8", "rocky9")
SHARE_SCOPES = ("none", "project", "cluster")
DESCRIPTION_PREFIX = "PAI "
EXACT_TYPE_RE = re.compile(r"^[a-z0-9-]+\.[a-z0-9]+$")
SUBNET_RE = re.compile(r"^subnet-[0-9a-f]{8,17}$")
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
REQUEST_ID_RE = re.compile(r"\s*\(Request ID:\s*[^)]*\)\s*$")

GPU_BASE_OS = "ubuntu2404"
GPU_ARCH = "x86_64"
BASE_STACK_NAMES = {"ubuntu2404": "pai-ubuntu2404"}  # --from-base choice -> default stack name
CREATE_STACK_PREFIX = "pai-"
EDH_INSTALLER = "SOCA_DEFAULT_INSTALLER"  # created_by of the stacks and the profile EDH's installer seeds
REFERENCE_TYPE = "g6e.4xlarge"            # the design's reference desktop; only used to suggest a command
PROFILE_DESCRIPTION_PREFIX = "PAI GPU desktops"
CLUSTER_KEYS = ("DCVAllowedInstances", "DCVDeniedInstances", "PrivateSubnets", "CustomAMIMap")
ALLOW_FROM_SSM = "EDH's DCVAllowedInstances (SSM)"
ALLOW_FROM_PROFILE = "EDH's default VDI profile"
DENY_FROM_SSM = "EDH's DCVDeniedInstances (SSM)"
FAMILY_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
AMI_ALIAS_RE = re.compile(r"^/aws/service/[A-Za-z0-9/._-]+$")
DENIED_CODES = ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedException")
EXPIRED_CODES = ("ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId", "RequestExpired")
# AWS's published GPU counts of the default PAI GPU families (the same in every Region that offers them). They
# are used only when EC2 cannot be read (no AWS credentials, Region or permission); EC2's DescribeInstanceTypes
# wins otherwise.
PUBLISHED_GPU_SIZES = {
    "g6e": {"xlarge": 1, "2xlarge": 1, "4xlarge": 1, "8xlarge": 1, "16xlarge": 1, "12xlarge": 4, "24xlarge": 4,
            "48xlarge": 8},
    "g7": {"2xlarge": 1, "4xlarge": 1, "8xlarge": 1, "12xlarge": 2, "24xlarge": 4, "48xlarge": 8},
}

ADMIN_HINT = (
    "These commands change EDH's software catalog, so they need an EDH admin's own token: sign in with an EDH "
    "admin account (`pai edh login --user <admin> --role operator`) or set PAI_EDH_USER and PAI_EDH_TOKEN to a "
    "short-lived admin token whose scope includes the paths printed by `pai edh admin stack scope`. "
    "A regular user's token is refused. Engineers do not need these commands: without a PAI stack they create "
    "desktops on EDH's default Ubuntu 24.04 x86_64 stack."
)


# ---------------------------------------------------------------------------
# EDH access with an EDH admin's own token
# ---------------------------------------------------------------------------

def edh_message(err) -> str:
    text = getattr(err, "message", None) or (err.args[0] if getattr(err, "args", None) else "") or str(err)
    return REQUEST_ID_RE.sub("", str(text)).strip()


def _edh_classes():
    from pai.edh import client as edh_client
    return edh_client


def is_edh_error(exc) -> bool:
    try:
        return isinstance(exc, _edh_classes().EdhError)
    except ImportError:
        return False


def is_auth_error(exc) -> bool:
    try:
        auth = _edh_classes().EdhAuthError
    except (ImportError, AttributeError):
        auth = ()
    return isinstance(exc, auth) or getattr(exc, "status", None) in (401, 403)


def edh_exit(err, stage=None, data=None) -> Exit:
    """Map an EdhError to the documented exit codes (the error's own exit code when it has one)."""
    edh_client = _edh_classes()
    status = getattr(err, "status", None)
    message = edh_message(err)
    code = getattr(err, "exit_code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        pass
    elif is_auth_error(err):
        code = EXIT_AUTH
    elif isinstance(err, getattr(edh_client, "EdhNotFound", ())) or status == 404:
        code = EXIT_NOT_FOUND
    elif isinstance(err, getattr(edh_client, "EdhValidationError", ())):
        code = EXIT_USAGE if status == 400 else EXIT_EDH
    elif not status:
        code = EXIT_TRANSPORT
    else:
        code = EXIT_EDH
    if status == 400 and "feature not available" in message.lower():
        code = EXIT_AUTH
    hint = ADMIN_HINT if code == EXIT_AUTH else None
    if code == EXIT_TRANSPORT:
        hint = "Check the portal URL, your network path to EDH and the TLS settings (edh.caBundle or edh.tlsPinSha256)."
    return Exit(code, message or "EDH request failed", hint=hint, data=data, stage=stage, edh_status=status,
                request_id=getattr(err, "request_id", None))


def _credential_error(exc) -> bool:
    """True when AWS has no usable credentials (as opposed to a permission the credentials lack)."""
    try:
        from botocore import exceptions as bce
    except ImportError:  # pragma: no cover - boto3 is a dependency of pai
        return False
    kinds = tuple(getattr(bce, name) for name in (
        "NoCredentialsError", "PartialCredentialsError", "TokenRetrievalError", "SSOTokenLoadError",
        "UnauthorizedSSOTokenError", "CredentialRetrievalError") if hasattr(bce, name))
    return isinstance(exc, kinds) or client_error_code(exc) in EXPIRED_CODES


class NoAwsRegion(Exit):
    """No AWS Region is configured: required AWS calls stop, optional reads are skipped."""


class AdminInvocation(Invocation):
    """Invocation with an EDH client for an EDH admin's own token (tests inject ``client``)."""

    def __init__(self, ctx, command, as_json=False):
        super().__init__(ctx, command, as_json)
        self._client = self.obj.get("client")
        self.aws_down = False   # set once an optional AWS read found no usable credentials or no Region

    @property
    def client(self):
        if self._client is None:
            from pai.edh.client import EdhClient
            from pai.edh.credentials import admin_store

            settings = self.settings
            self._client = EdhClient(settings, store=admin_store(settings))
            self.obj["client"] = self._client
        return self._client

    @property
    def user(self) -> str | None:
        """The EDH user the token belongs to (after the first call the client knows it)."""
        return getattr(self.client, "user", None) or getattr(self.settings, "user", None)

    def aws(self):
        """boto3 session with the caller's own credentials in EDH's Region; the Region is never guessed."""
        if self._aws is None:
            import boto3

            settings = self.settings
            session = boto3.Session(profile_name=getattr(settings, "aws_profile", None) or None,
                                    region_name=getattr(settings, "region", None) or None)
            if not session.region_name:
                raise NoAwsRegion(EXIT_USAGE, "no AWS Region: set edh.region to EDH's Region (or AWS_DEFAULT_REGION, "
                                              "or a Region in your AWS profile)",
                                  hint="The stack commands read EDH's configuration and the images in EDH's own "
                                       "Region and never guess it.")
            self._aws = session
            self.obj["aws_session"] = session
        return self._aws

    def aws_optional(self, what: str, fn):
        """Run an optional read-only AWS call; None (with a warning) without usable credentials, a Region or
        permission."""
        if self.aws_down:
            return None
        try:
            return fn()
        except NoAwsRegion:
            self.aws_down = True
            self.warn(f"no AWS Region (edh.region, AWS_DEFAULT_REGION or your AWS profile): {what} and the other AWS "
                      "checks are skipped")
            return None
        except Exit:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped below or re-raised
            if _credential_error(exc):
                self.aws_down = True
                self.warn(f"no usable AWS credentials: {what} and the other AWS checks are skipped")
                return None
            if client_error_code(exc) in DENIED_CODES:
                self.warn(f"AWS denied {what}: not checked")
                return None
            raise

    def map_error(self, exc):
        if is_edh_error(exc):
            return edh_exit(exc)
        return super().map_error(exc)


def _index(message) -> dict:
    """EDH returns catalog lists as {"<id>": {...}}; a sentence means "none"."""
    if not isinstance(message, dict):
        return {}
    return {int(k): v for k, v in message.items() if str(k).isdigit() and isinstance(v, dict)}


def get_stacks(client) -> dict:
    try:
        return _index(client.request("GET", STACKS_PATH))
    except Exception as exc:  # noqa: BLE001
        # EDH answers "No AMI found" (HTTP 500) when no stack is active.
        if is_edh_error(exc) and "no ami found" in edh_message(exc).lower():
            return {}
        raise


def get_profiles(client) -> dict:
    return _index(client.request("GET", PROFILES_PATH))


def find_named(items: dict, key: str, name: str) -> tuple:
    for item_id, item in sorted(items.items()):
        if item.get(key) == name and item.get("is_active", True) is not False:
            return item_id, item
    return None, None


def admin_status(inv: AdminInvocation) -> tuple:
    """Refuse unless EDH accepts the token for its admin-only catalog. Returns (VDI profiles, confirmed).

    EDH answers 401 on the admin catalog for a user who is not an EDH admin (sudoer) and for a token whose
    scope lacks the path; either way nothing may be changed. EDH's directory flag (GET /api/ldap/sudo) then
    decides: an explicit "no admin rights" refuses as well, and ``confirmed`` is True only when EDH confirmed
    the flag. It is None when the token may not read the flag (path outside its scope) or EDH could not say;
    commands then refuse to write (see ``require_confirmed_admin``).
    """
    client = inv.client
    try:
        profiles = get_profiles(client)
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, getattr(_edh_classes(), "EdhNotLoggedIn", ())):
            raise Exit(EXIT_AUTH, "no EDH token found: sign in with an EDH admin account first", hint=ADMIN_HINT)
        if is_edh_error(exc) and is_auth_error(exc):
            raise Exit(EXIT_AUTH, "refused: this token cannot use EDH's admin-only software catalog "
                                  f"(HTTP {getattr(exc, 'status', None)}); it is not an EDH admin token",
                       hint=ADMIN_HINT, edh_status=getattr(exc, "status", None),
                       request_id=getattr(exc, "request_id", None))
        raise
    user = inv.user
    confirmed = None
    if user:
        try:
            client.request("GET", SUDO_PATH, params={"user": user})
            confirmed = True
        except Exception as exc:  # noqa: BLE001
            if not is_edh_error(exc):
                raise
            if getattr(exc, "status", None) == 403:
                raise Exit(EXIT_AUTH, f"refused: EDH reports that {user} has no admin (sudo) rights",
                           hint=ADMIN_HINT, edh_status=403)
            if getattr(exc, "status", None) != 401:
                inv.warn(f"could not read the admin flag of {user}: {edh_message(exc)}")
    return profiles, confirmed


def require_admin(inv: AdminInvocation) -> dict:
    """Refuse unless EDH accepts the token for its admin-only catalog. Returns the VDI profiles."""
    return admin_status(inv)[0]


def _unconfirmed_text(inv) -> str:
    who = getattr(inv, "user", None) or "the token's user"
    return (f"EDH did not confirm that {who} is an EDH admin (the token may not read GET {SUDO_PATH}, or EDH "
            "could not tell)")


def require_confirmed_admin(inv, confirmed) -> None:
    """Refuse every write unless EDH confirmed the admin flag of the token's user."""
    if confirmed is True:
        return
    raise Exit(EXIT_AUTH, f"refused: {_unconfirmed_text(inv)}, so nothing was changed",
               hint=f"Use a token whose scope includes GET {SUDO_PATH} (`pai edh login --role operator` does; "
                    "`pai edh admin stack scope` prints the scope). " + ADMIN_HINT)


# ---------------------------------------------------------------------------
# AWS side: the image and EDH's private subnets
# ---------------------------------------------------------------------------

def describe_pai_image(inv: Invocation, ami_id: str, stack: str | None) -> dict:
    """The PAI image's DescribeImages item after the checks (``stack`` None: the stack takes the image's family)."""
    if not AMI_RE.match(ami_id or ""):
        raise Exit(EXIT_USAGE, f"invalid AMI id {ami_id!r}")
    ec2 = inv.aws().client("ec2")
    try:
        images = ec2.describe_images(ImageIds=[ami_id]).get("Images", [])
    except Exception as exc:  # noqa: BLE001
        if client_error_code(exc) in ("InvalidAMIID.NotFound", "InvalidAMIID.Unavailable", "InvalidAMIID.Malformed"):
            images = []
        else:
            raise
    if not images:
        raise Exit(EXIT_NOT_FOUND, f"AMI {ami_id} not found in this account and Region")
    image = images[0]
    tags = tag_dict(image.get("Tags"))
    if "pai:stack" not in tags:
        raise Exit(EXIT_USAGE, f"AMI {ami_id} is not a PAI desktop image (no pai:stack tag)",
                   hint="PAI desktop images carry the tag pai:stack (`pai edh image bake --execute` makes one); without "
                        "one, use `pai edh admin stack create --from-base ubuntu2404`.")
    owner = image.get("OwnerId")
    if owner and owner != inv.aws().client("sts").get_caller_identity()["Account"]:
        raise Exit(EXIT_USAGE, f"AMI {ami_id} belongs to another AWS account; register images baked in this account")
    if image.get("Public"):
        raise Exit(EXIT_USAGE, f"AMI {ami_id} is public; PAI images must be private",
                   hint=f"aws ec2 modify-image-attribute --image-id {ami_id} --launch-permission 'Remove=[{{Group=all}}]'")
    if image.get("State") != "available":
        raise Exit(EXIT_USAGE, f"AMI {ami_id} is {image.get('State')}; wait until it is available")
    if image.get("Architecture") != "x86_64":
        raise Exit(EXIT_USAGE, f"AMI {ami_id} is not x86_64")
    family = tags["pai:stack"]
    if stack and not stack.startswith(family):
        inv.warn(f"AMI {ami_id} belongs to image family {family}, which does not match stack {stack}")
    if tags.get("pai:protected") != "true":
        inv.warn(f"AMI {ami_id} is not tagged pai:protected=true, so the PAI guardrail does not cover it")
    return image


def image_summary(image: dict) -> str:
    entry = catalog_entry(image)
    return (f"{entry['ami_id']} {entry['name'] or ''}: Isaac Sim {entry['isaac_sim'] or '?'}, Isaac Lab "
            f"{entry['isaac_lab'] or '?'}, NVIDIA {entry['driver'] or '?'} (recipe {entry['recipe_version'] or '?'}, "
            f"validated: {'yes' if entry['validated'] else 'no'})")


def _live_entry(inv: Invocation, ami_id: str | None) -> dict | None:
    """Catalog entry of the AMI the stack uses now (best effort: the AMI may be gone)."""
    if not ami_id or not AMI_RE.match(ami_id):
        return {"ami_id": ami_id} if ami_id else None
    try:
        images = inv.aws().client("ec2").describe_images(ImageIds=[ami_id]).get("Images", [])
    except Exception:  # noqa: BLE001
        images = []
    return catalog_entry(images[0]) if images else {"ami_id": ami_id}


def edh_private_subnets(inv: AdminInvocation, profiles: dict, explicit: str | None) -> list:
    """Subnets for a new profile: --subnets, else EDH's own PrivateSubnets key (read only), else the
    subnets of EDH's default profile. EDH accepts only members of its PrivateSubnets list."""
    if explicit:
        subnets = [s.strip() for s in explicit.split(",") if s.strip()]
        bad = [s for s in subnets if not SUBNET_RE.match(s)]
        if bad:
            raise Exit(EXIT_USAGE, f"invalid subnet ids: {', '.join(bad)}")
        return subnets
    cluster_id = getattr(inv.settings, "cluster_id", None)
    if cluster_id:
        name = f"/edh/{cluster_id}/configuration/PrivateSubnets"
        try:
            value = inv.aws().client("ssm").get_parameter(Name=name)["Parameter"]["Value"]
            parsed = ast.literal_eval(value) if value.strip().startswith("[") else value.split(",")
            subnets = [str(s).strip() for s in parsed if SUBNET_RE.match(str(s).strip())]
            if subnets:
                return subnets
        except Exception as exc:  # noqa: BLE001
            if client_error_code(exc) not in ("ParameterNotFound", "AccessDenied", "AccessDeniedException") \
                    and not isinstance(exc, (ValueError, SyntaxError)):
                raise
    for item in profiles.values():
        if item.get("profile_name") == "default" and item.get("allowed_subnet_ids"):
            return [s.strip() for s in str(item["allowed_subnet_ids"]).split(",") if SUBNET_RE.match(s.strip())]
    raise Exit(EXIT_USAGE, "cannot determine EDH's private subnets for the new profile; pass --subnets",
               hint="Use the subnet ids of /edh/<cluster_id>/configuration/PrivateSubnets.")


def configured_types(settings) -> list:
    types = []
    for value in (getattr(settings, "instance_type", None), *(getattr(settings, "fallback_instance_types", ()) or ()),
                  ((getattr(settings, "reserved", None) or {}).get("instance_type"))):
        if value and value not in types:
            types.append(value)
    return types


def wanted_types(profile_name: str, explicit: str | None, settings, allow_empty: bool = False) -> list:
    """--instance-types, else the catalog profile's fixed sizes plus the configured desktop types."""
    if explicit:
        types = [t.strip() for t in explicit.split(",") if t.strip()]
    else:
        known = KNOWN_PROFILES.get(profile_name, {"types": [], "with_config_types": True})
        types = list(known["types"])
        if known.get("with_config_types"):
            types += [t for t in configured_types(settings) if t not in types]
    if not types and not allow_empty:
        raise Exit(EXIT_USAGE, f"no instance types for profile {profile_name}; pass --instance-types")
    bad = [t for t in types if not EXACT_TYPE_RE.match(t)]
    if bad:
        raise Exit(EXIT_USAGE, f"profiles list exact instance sizes only (no patterns): {', '.join(bad)}",
                   hint="A pattern such as g6e.* would also offer the multi-GPU sizes.")
    return types


def check_single_gpu(inv: Invocation, types: list) -> None:
    """Refuse sizes without exactly one NVIDIA GPU: multi-GPU desktops are never idle-stopped and only GPU 0
    encodes the display."""
    found = {}
    for start in range(0, len(types), 100):
        page = inv.aws().client("ec2").describe_instance_types(InstanceTypes=types[start:start + 100])
        for item in page.get("InstanceTypes", []):
            gpus = (item.get("GpuInfo") or {}).get("Gpus", [])
            found[item["InstanceType"]] = (sum(g.get("Count", 0) for g in gpus),
                                           all(g.get("Manufacturer") == "NVIDIA" for g in gpus))
    problems = []
    for itype in types:
        count, nvidia = found.get(itype, (None, False))
        if count is None:
            problems.append(f"{itype} (unknown in this Region)")
        elif count != 1 or not nvidia:
            problems.append(f"{itype} ({count} GPUs)")
    if problems:
        raise Exit(EXIT_USAGE, "desktop profiles take single-GPU NVIDIA sizes only: " + ", ".join(problems))


def stack_view(stack_id, item: dict, profiles: dict) -> dict:
    profile = item.get("profile") or profiles.get(item.get("virtual_desktop_profile_id")) or {}
    return {
        "id": stack_id,
        "name": item.get("stack_name"),
        "ami_id": item.get("ami_id"),
        "base_os": item.get("ami_base_os"),
        "root_size_gb": item.get("ami_root_disk_size"),
        "profile": profile.get("profile_name"),
        "profile_id": item.get("virtual_desktop_profile_id"),
        "share_scope": item.get("share_scope") or "cluster",
        "projects": item.get("allowed_projects") or [],
        "project_ids": item.get("project_ids") or [],
        "launch_tenancy": item.get("launch_tenancy"),
        "hardware_profile_id": item.get("hardware_profile_id"),
    }


_KEEP = object()


def stack_put_form(stack_id, item: dict, *, ami_id: str | None = None, base_os: str | None = None,
                   root_size: int | None = None, profile_id=_KEEP, description: str | None = None) -> dict:
    """PUT body that keeps every current value of the stack and applies the given changes (GET-merge-PUT).

    EDH's PUT clears optional fields it is not sent (description, hardware profile, volume acceleration,
    tenancy); the thumbnail is kept. stack_name and share_scope cannot change and are not sent. ``profile_id``
    None means "the profile created earlier in the same run" (filled in just before the call).
    """
    current_root = item.get("ami_root_disk_size")
    form = {
        "software_stack_id": str(stack_id),
        "ami_id": ami_id or item.get("ami_id"),
        "base_os": base_os or item.get("ami_base_os"),
        "root_size": str(root_size if root_size is not None else (current_root if current_root is not None else 0)),
        "virtual_desktop_profile_id": (str(item.get("virtual_desktop_profile_id")) if profile_id is _KEEP
                                       else None if profile_id is None else str(profile_id)),
        "launch_tenancy": item.get("launch_tenancy") or "default",
        "description": (item.get("description") or "") if description is None else description,
    }
    if (item.get("launch_tenancy") or "").lower() == "host" and item.get("launch_host") not in (None, "", "None", "false"):
        form["launch_host"] = str(item["launch_host"])
    if item.get("hardware_profile_id") is not None:
        form["hardware_profile_id"] = str(item["hardware_profile_id"])
    if item.get("volume_acceleration") not in (None, ""):
        form["volume_acceleration"] = str(item["volume_acceleration"])
    required = ("base_os",) if profile_id is None else ("base_os", "virtual_desktop_profile_id")
    for key in required:
        if form[key] in (None, "None", ""):
            raise Exit(EXIT_EDH, f"stack {stack_id} has no {key} in EDH's answer; refusing to send a partial update")
    return form


def merged_put_form(stack_id, item: dict, ami_id: str, description: str | None) -> dict:
    """PUT body that keeps every current value of the stack and changes the AMI (GET-merge-PUT)."""
    return stack_put_form(stack_id, item, ami_id=ami_id, description=description)


def default_description(image: dict) -> str:
    entry = catalog_entry(image)
    return (f"{DESCRIPTION_PREFIX}{tag_dict(image.get('Tags')).get('pai:stack', 'desktop')} image: Isaac Sim "
            f"{entry['isaac_sim'] or '?'}, Isaac Lab {entry['isaac_lab'] or '?'}, NVIDIA {entry['driver'] or '?'} "
            f"(recipe {entry['recipe_version'] or '?'}, {entry['ami_id']})")[:500]


# ---------------------------------------------------------------------------
# create: EDH's configuration, the source image and the instance types
# ---------------------------------------------------------------------------

def parse_config_value(value):
    """EDH stores lists and maps in SSM as Python literals (``['g6e.*', ...]``); JSON and CSV are accepted too."""
    text = str(value or "").strip()
    if not text:
        return None
    if text[:1] in "[{(":
        try:
            return ast.literal_eval(text)
        except (ValueError, SyntaxError):
            try:
                return json.loads(text)
            except ValueError:
                return None
    return [item.strip() for item in text.split(",") if item.strip()]


def cluster_config(inv: AdminInvocation) -> dict:
    """EDH's own configuration keys under /edh/<cluster_id>/configuration (one read-only GetParameters call)."""
    cluster_id = getattr(inv.settings, "cluster_id", None)
    if not cluster_id:
        inv.warn("no EDH cluster id (edh.clusterId or `pai edh --cluster-id`): EDH's configuration in SSM is not read")
        return {}
    names = {f"/edh/{cluster_id}/configuration/{key}": key for key in CLUSTER_KEYS}
    answer = inv.aws_optional(f"EDH's configuration (SSM /edh/{cluster_id}/configuration)",
                              lambda: inv.aws().client("ssm").get_parameters(Names=list(names)))
    if answer is None:
        return {}
    config = {}
    for parameter in answer.get("Parameters", []):
        key = names.get(parameter.get("Name"))
        if key:
            config[key] = parse_config_value(parameter.get("Value"))
    if not config:
        inv.warn(f"EDH's configuration keys do not exist under /edh/{cluster_id}/configuration in this AWS Region: "
                 "check the cluster id and edh.region")
    return config


def _csv(value) -> list:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def default_profile(profiles: dict) -> dict:
    for profile_id, item in sorted(profiles.items()):
        if profile_id == 1 or item.get("profile_name") == "default":
            return item
    return {}


def profile_types_for_arch(profile: dict, arch: str) -> list | None:
    """EDH's own list of the instance types a profile allows for one architecture (None when unreadable)."""
    raw = profile.get("allowed_instance_types")
    try:
        allowed = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(allowed, dict) or not isinstance(allowed.get(arch), list):
        return None
    return [str(t) for t in allowed[arch]]


def cluster_lists(inv, config: dict, profiles: dict) -> dict:
    """The cluster's allow and deny lists: SSM first, else the allow list of EDH's default profile."""
    lists = {"allow": None, "allow_source": None, "deny": None, "deny_source": None}
    allow, deny = config.get("DCVAllowedInstances"), config.get("DCVDeniedInstances")
    if isinstance(allow, (list, tuple)) and allow:
        lists.update(allow=[str(p) for p in allow], allow_source=ALLOW_FROM_SSM)
    else:
        patterns = _csv(default_profile(profiles).get("pattern_allowed_instance_types"))
        if patterns:
            lists.update(allow=patterns, allow_source=ALLOW_FROM_PROFILE)
        else:
            inv.warn("the cluster's allow list could not be read (DCVAllowedInstances or EDH's default profile): "
                     "not checked")
    if isinstance(deny, (list, tuple)):
        lists.update(deny=[str(p) for p in deny], deny_source=DENY_FROM_SSM)
    else:
        inv.warn("the cluster's deny list (DCVDeniedInstances in SSM) could not be read: not checked")
    return lists


def cluster_private_subnets(config: dict, profiles: dict) -> list:
    """EDH's private subnets: its PrivateSubnets key, else the subnets of its default profile."""
    value = config.get("PrivateSubnets")
    if isinstance(value, (list, tuple)):
        subnets = [str(s).strip() for s in value if SUBNET_RE.match(str(s).strip())]
        if subnets:
            return subnets
    return [s for s in _csv(default_profile(profiles).get("allowed_subnet_ids")) if SUBNET_RE.match(s)]


def family_of(itype: str) -> str:
    return itype.split(".", 1)[0]


def size_rank(itype: str) -> float:
    size = itype.split(".", 1)[1] if "." in itype else itype
    match = re.fullmatch(r"(\d*)xlarge", size)
    if match:
        return float(match.group(1) or 1)
    return {"nano": 0.01, "micro": 0.02, "small": 0.05, "medium": 0.25, "large": 0.5}.get(size, 10000.0)


def parse_families(text: str) -> list:
    families = list(dict.fromkeys(f.strip().lower() for f in text.split(",") if f.strip()))
    bad = [f for f in families if not FAMILY_RE.match(f)]
    if bad or not families:
        raise Exit(EXIT_USAGE, f"--families takes instance families such as g6e,g7 (got {text!r})")
    return families


def parse_exact_types(text: str) -> list:
    types = list(dict.fromkeys(t.strip() for t in text.split(",") if t.strip()))
    bad = [t for t in types if not EXACT_TYPE_RE.match(t)]
    if bad or not types:
        raise Exit(EXIT_USAGE, f"profiles list exact instance sizes only (no patterns): {', '.join(bad) or text!r}",
                   hint="A pattern such as g6e.* would also offer the multi-GPU sizes; --families lists the "
                        "single-GPU sizes of a family for you.")
    return types


def parse_subnets(text: str) -> list:
    subnets = list(dict.fromkeys(s.strip() for s in text.split(",") if s.strip()))
    bad = [s for s in subnets if not SUBNET_RE.match(s)]
    if bad or not subnets:
        raise Exit(EXIT_USAGE, f"invalid subnet ids: {', '.join(bad) or text!r}")
    return subnets


def gpu_facts(item: dict) -> dict:
    """GPU count (whole GPUs), maker and architectures of one DescribeInstanceTypes item."""
    gpus = (item.get("GpuInfo") or {}).get("Gpus") or []
    whole = sum(int(g.get("Count") or 0) for g in gpus)
    fractional = any(0 < float(g.get("GpuPartitionSize") or 1) < 1 for g in gpus) or \
        (whole == 0 and any(g.get("LogicalGpuCount") for g in gpus))
    return {"gpus": whole, "fractional": bool(fractional),
            "nvidia": bool(gpus) and all(g.get("Manufacturer") == "NVIDIA" for g in gpus),
            "archs": [str(a) for a in (item.get("ProcessorInfo") or {}).get("SupportedArchitectures") or []],
            "metal": bool(item.get("BareMetal")),
            "gpu_name": " ".join(str(gpus[0].get(k) or "") for k in ("Manufacturer", "Name")).strip() if gpus else ""}


def published_facts() -> dict:
    return {f"{family}.{size}": {"gpus": count, "fractional": False, "nvidia": True, "archs": [GPU_ARCH],
                                 "metal": False, "gpu_name": "NVIDIA"}
            for family, sizes in PUBLISHED_GPU_SIZES.items() for size, count in sizes.items()}


def ec2_instance_facts(inv: AdminInvocation, values: list) -> dict | None:
    """{type: facts} from EC2 DescribeInstanceTypes (exact names or family.* filters); None without AWS."""
    def read():
        ec2 = inv.aws().client("ec2")
        facts, token = {}, None
        while True:
            kwargs = {"Filters": [{"Name": "instance-type", "Values": sorted(values)}], "MaxResults": 100}
            if token:
                kwargs["NextToken"] = token
            page = ec2.describe_instance_types(**kwargs)
            for item in page.get("InstanceTypes", []):
                facts[item["InstanceType"]] = gpu_facts(item)
            token = page.get("NextToken")
            if not token:
                return facts

    return inv.aws_optional("the instance types (EC2 DescribeInstanceTypes)", read)


def region_offerings(inv: AdminInvocation, types: list) -> set | None:
    """Which of these exact instance types the Region offers (EC2 DescribeInstanceTypeOfferings); None when not
    readable."""
    def read():
        ec2 = inv.aws().client("ec2")
        offered = set()
        names = sorted(set(types))
        for start in range(0, len(names), 100):
            token = None
            while True:
                kwargs = {"LocationType": "region",
                          "Filters": [{"Name": "instance-type", "Values": names[start:start + 100]}],
                          "MaxResults": 1000}
                if token:
                    kwargs["NextToken"] = token
                page = ec2.describe_instance_type_offerings(**kwargs)
                offered |= {o["InstanceType"] for o in page.get("InstanceTypeOfferings", []) if o.get("InstanceType")}
                token = page.get("NextToken")
                if not token:
                    break
        return offered

    if not types:
        return set()
    return inv.aws_optional("the Region's instance type offerings (EC2 DescribeInstanceTypeOfferings)", read)


def _first_match(itype: str, patterns) -> str | None:
    for pattern in patterns or ():
        if fnmatch.fnmatchcase(itype, pattern):
            return pattern
    return None


def edh_region_list(profiles: dict, arch: str) -> dict | None:
    """EDH's own instance list for its Region: the sizes its default profile lists for one architecture.

    EDH stores, with every profile, each size of the profile's patterns that EC2 described in EDH's Region at
    that time. For the families its patterns cover, the default profile therefore tells which sizes the Region
    has, without AWS credentials. None when the profile or its list cannot be read.
    """
    profile = default_profile(profiles)
    known = profile_types_for_arch(profile, arch)
    patterns = _csv(profile.get("pattern_allowed_instance_types"))
    if known is None or not patterns:
        return None
    return {"types": set(known), "patterns": patterns}


def type_problems(itype: str, facts: dict | None, arch: str, multi_gpu: bool, lists: dict, offered,
                  edh_region: dict | None, unknown: str) -> list:
    """Why an instance size cannot be in the PAI GPU profile (empty when it can)."""
    if facts is None:
        return [unknown]
    problems = []
    if facts["fractional"]:
        problems.append("fractional GPU (PAI desktops use whole GPUs)")
    elif facts["gpus"] == 0:
        problems.append("no GPU")
    elif not facts["nvidia"]:
        problems.append("not an NVIDIA GPU")
    elif facts["gpus"] > 1 and not multi_gpu:
        problems.append(f"{facts['gpus']} GPUs (multi-GPU sizes need --multi-gpu)")
    if facts.get("metal"):
        problems.append("bare metal")
    if arch not in facts["archs"]:
        problems.append(f"{'/'.join(facts['archs']) or 'unknown architecture'}, not {arch} like the stack")
    if lists.get("allow") is not None and not _first_match(itype, lists["allow"]):
        problems.append("not in the cluster's allow list")
    denied = _first_match(itype, lists.get("deny"))
    if denied:
        problems.append(f"denied by the cluster's deny list ({denied})")
    if offered is not None:
        if itype not in offered:
            problems.append("not offered in this Region")
    elif edh_region is not None and _first_match(itype, edh_region["patterns"]) and itype not in edh_region["types"]:
        problems.append("not in EDH's instance list for this Region")
    return problems


def check_types(inv: AdminInvocation, *, candidates: list | None, families: list, arch: str, multi_gpu: bool,
                lists: dict, profiles: dict) -> dict:
    """Facts and problems of instance sizes: the given candidates, or every size of the families."""
    values = sorted(candidates) if candidates is not None else [f"{f}.*" for f in families]
    facts = ec2_instance_facts(inv, values)
    source = "EC2 DescribeInstanceTypes"
    unknown = "unknown in this Region (EC2 does not describe it)"
    if facts is None:
        wanted = sorted({family_of(t) for t in candidates} if candidates is not None else set(families))
        missing = [f for f in wanted if f not in PUBLISHED_GPU_SIZES]
        if missing:
            raise Exit(EXIT_USAGE, f"without EC2 DescribeInstanceTypes the GPU sizes of {', '.join(missing)} cannot "
                                   "be checked",
                       hint="Use AWS credentials that may call EC2 DescribeInstanceTypes (read-only), or keep to the "
                            "families " + ", ".join(PUBLISHED_GPU_SIZES) + ".")
        facts, source = published_facts(), "AWS's published GPU sizes (EC2 not readable)"
        unknown = "not among AWS's published sizes of its family (check it with AWS credentials)"
    if candidates is None:
        candidates = sorted((t for t in facts if family_of(t) in families and EXACT_TYPE_RE.match(t)),
                            key=lambda t: (families.index(family_of(t)), size_rank(t), t))
    offered = region_offerings(inv, candidates) if source.startswith("EC2") else None
    edh_region = edh_region_list(profiles, arch) if offered is None else None
    if edh_region is not None and not any(_first_match(t, edh_region["patterns"]) for t in candidates):
        edh_region = None   # the default profile does not cover these families, so it cannot tell
    problems = {t: type_problems(t, facts.get(t), arch, multi_gpu, lists, offered, edh_region, unknown)
                for t in candidates}
    region = ("EC2 offerings" if offered is not None else
              "EDH's instance list (default profile)" if edh_region is not None else None)
    if region is None and candidates:
        inv.warn("the Region's offerings were not checked; EDH looks the sizes up when it stores the profile")
    return {"candidates": candidates, "facts": {t: facts.get(t) for t in candidates}, "problems": problems,
            "facts_source": source, "region_source": region}


def select_types(inv: AdminInvocation, *, families: list, explicit: list | None, multi_gpu: bool, arch: str,
                 lists: dict, profiles: dict) -> dict:
    """The sizes of a new or converged profile; explicit sizes must pass every check."""
    checked = check_types(inv, candidates=explicit, families=families, arch=arch, multi_gpu=multi_gpu, lists=lists,
                          profiles=profiles)
    left_out = [{"type": t, "reasons": r} for t, r in checked["problems"].items() if r]
    chosen = [t for t in checked["candidates"] if not checked["problems"][t]]
    if explicit is not None and left_out:
        raise Exit(EXIT_USAGE, "these instance types cannot be in the profile: "
                   + "; ".join(f"{x['type']} ({', '.join(x['reasons'])})" for x in left_out), data={"left_out": left_out})
    if not checked["candidates"]:
        raise Exit(EXIT_NOT_FOUND, f"EC2 knows no instance sizes of {', '.join(families)} in this Region",
                   hint="Check --families and the AWS Region (edh.region).")
    if not chosen:
        raise Exit(EXIT_USAGE, f"no instance size of {', '.join(families)} passes the checks",
                   hint="Left out: " + "; ".join(f"{x['type']} ({', '.join(x['reasons'])})" for x in left_out),
                   data={"left_out": left_out})
    return {**checked, "types": chosen, "left_out": left_out, "kept": False}


def review_kept_types(inv: AdminInvocation, profile_name: str, current: list, *, arch: str, lists: dict,
                      profiles: dict) -> dict:
    """An existing profile keeps its sizes when no type option is given; problems become warnings."""
    patterns = [t for t in current if not EXACT_TYPE_RE.match(t)]
    exact = [t for t in current if EXACT_TYPE_RE.match(t)]
    if patterns:
        inv.warn(f"profile {profile_name} lists patterns ({', '.join(patterns)}), which also offer multi-GPU sizes; "
                 "pass --families or --instance-types to replace them with exact sizes")
    checked = {"candidates": exact, "facts": {}, "problems": {}, "facts_source": None, "region_source": None}
    if exact:
        try:
            checked = check_types(inv, candidates=exact, families=[], arch=arch, multi_gpu=True, lists=lists,
                                  profiles=profiles)
        except Exit as exc:
            if exc.code != EXIT_USAGE:
                raise
            inv.warn(f"the sizes of profile {profile_name} were not checked: {exc.message}")
    for itype, reasons in checked["problems"].items():
        if reasons:
            inv.warn(f"profile {profile_name} keeps {itype}: {', '.join(reasons)}; pass --families or "
                     "--instance-types to change its sizes")
    return {**checked, "types": list(current), "left_out": [], "kept": True}


def root_volume_gb(image: dict | None) -> int | None:
    if not image:
        return None
    root = image.get("RootDeviceName")
    for mapping in image.get("BlockDeviceMappings") or []:
        if mapping.get("DeviceName") == root and (mapping.get("Ebs") or {}).get("VolumeSize"):
            return int(mapping["Ebs"]["VolumeSize"])
    return None


def latest_pai_image(inv: AdminInvocation, stack: str | None) -> str:
    """The newest available, private x86_64 PAI image of this account and Region (of the stack's family)."""
    images = [i for i in _describe_pai_images(inv.aws().client("ec2"))
              if i.get("State") == "available" and not i.get("Public") and i.get("Architecture") == GPU_ARCH]
    if stack:
        images = [i for i in images if stack == tag_dict(i.get("Tags")).get("pai:stack")
                  or stack.startswith(f"{tag_dict(i.get('Tags')).get('pai:stack')}-")]
    if not images:
        raise Exit(EXIT_NOT_FOUND, "no available private x86_64 PAI image (tag pai:stack) in this account and Region"
                   + (f" for stack {stack}" if stack else ""),
                   hint="Bake one with `pai edh image bake --execute`, or use --from-base ubuntu2404 (EDH's Ubuntu 24.04 "
                        "base).")
    families = sorted({tag_dict(i.get("Tags")).get("pai:stack") for i in images})
    if not stack and len(families) > 1:
        raise Exit(EXIT_USAGE, f"PAI images of several families exist ({', '.join(families)})",
                   hint="Pass --stack <family> or --from-image <AMI id>.")
    return images[0]["ImageId"]


def check_ubuntu2404(inv: AdminInvocation, image: dict) -> None:
    """PAI GPU stacks are Ubuntu 24.04: an image's own OS tag, else the name of the image it was baked from."""
    tags = tag_dict(image.get("Tags"))
    ami_id = image.get("ImageId")
    stated = tags.get("pai:os") or tags.get("pai:base-os")
    if stated:
        if stated.lower().replace("-", "").replace(".", "").replace(" ", "") not in (GPU_BASE_OS, "ubuntu2404lts"):
            raise Exit(EXIT_USAGE, f"AMI {ami_id} is {stated}; PAI GPU stacks are Ubuntu 24.04 ({GPU_BASE_OS})")
        return
    base = tags.get("pai:base-ami")
    if base and AMI_RE.match(base):
        def read():
            try:
                return inv.aws().client("ec2").describe_images(ImageIds=[base]).get("Images", [])
            except Exception as exc:  # noqa: BLE001
                if client_error_code(exc) in ("InvalidAMIID.NotFound", "InvalidAMIID.Unavailable"):
                    return []
                raise

        found = inv.aws_optional("the base image of the PAI image", read) or []
        text = " ".join(str(found[0].get(k) or "") for k in ("Name", "Description")).lower() if found else ""
        if "24.04" in text or "noble" in text:
            return
    inv.warn(f"could not confirm from its tags that {ami_id} is Ubuntu 24.04; PAI recipes bake on Ubuntu 24.04 and "
             f"EDH starts its desktops as {GPU_BASE_OS}")


def edh_base_image(stacks: dict, base: str, config: dict) -> dict:
    """EDH's own base image: the default stack its installer registered (base OS and x86_64), else CustomAMIMap."""
    for stack_id, item in sorted(stacks.items()):
        if item.get("created_by") == EDH_INSTALLER and item.get("ami_base_os") == base \
                and item.get("ami_arch") == GPU_ARCH and item.get("is_active", True) is not False:
            ami_id = str(item.get("ami_id") or "")
            if not (AMI_RE.match(ami_id) or AMI_ALIAS_RE.match(ami_id)):
                raise Exit(EXIT_EDH, f"EDH's default stack {item.get('stack_name')!r} has no usable AMI id")
            return {"ami_id": ami_id, "source": f"EDH's default stack {item.get('stack_name')!r} (id {stack_id})"}
    amimap = config.get("CustomAMIMap")
    ami_id = ((amimap.get(GPU_ARCH) or {}).get(base) if isinstance(amimap, dict) else None) or ""
    if AMI_RE.match(str(ami_id)) or AMI_ALIAS_RE.match(str(ami_id)):
        return {"ami_id": str(ami_id), "source": f"EDH's CustomAMIMap ({GPU_ARCH}, {base})"}
    raise Exit(EXIT_NOT_FOUND, f"EDH has no {base} {GPU_ARCH} base image: no active default stack of EDH's installer "
                               "and no CustomAMIMap entry",
               hint="Use --from-image with a PAI image, or restore EDH's default Ubuntu 24.04 stack.")


def describe_base_image(inv: AdminInvocation, ami_id: str) -> dict | None:
    """DescribeImages of EDH's base image (optional: only for its root size, state and the catalog)."""
    if not AMI_RE.match(ami_id):
        return None

    def read():
        try:
            return inv.aws().client("ec2").describe_images(ImageIds=[ami_id]).get("Images", [])
        except Exception as exc:  # noqa: BLE001
            if client_error_code(exc) in ("InvalidAMIID.NotFound", "InvalidAMIID.Unavailable"):
                return []
            raise

    images = inv.aws_optional("EDH's base image (EC2 DescribeImages)", read)
    if images is None:
        return None
    if not images:
        inv.warn(f"EDH's base image {ami_id} is not visible in this account and Region; EDH checks it when the stack "
                 "is stored")
        return None
    image = images[0]
    if image.get("Architecture") not in (None, GPU_ARCH):
        raise Exit(EXIT_EDH, f"EDH's base image {ami_id} is {image.get('Architecture')}, not {GPU_ARCH}")
    if image.get("State") not in (None, "available"):
        raise Exit(EXIT_USAGE, f"EDH's base image {ami_id} is {image.get('State')}")
    return image


def base_description(ami_id: str) -> str:
    return (f"{DESCRIPTION_PREFIX}GPU desktop for early tests: EDH's Ubuntu 24.04 x86_64 base image without PAI "
            f"software ({ami_id}); EDH installs the NVIDIA GRID driver when a desktop first starts")[:500]


def profile_description(types: list) -> str:
    families = list(dict.fromkeys(family_of(t) for t in types))
    return f"{PROFILE_DESCRIPTION_PREFIX}: exact NVIDIA GPU sizes of {', '.join(families)}"[:500]


def is_pai_gpu_profile(name) -> bool:
    return str(name or "").startswith(DEFAULT_GPU_PROFILE)


def engineer_type(types: list, settings) -> str:
    """The instance type of the example desktop command: the configured one, else the reference desktop, else
    the profile's first exact size (a profile that still lists patterns matches them)."""
    exact = [t for t in types if EXACT_TYPE_RE.match(t)]
    patterns = [t for t in types if t not in exact]
    for candidate in (getattr(settings, "instance_type", None), REFERENCE_TYPE):
        if candidate and (candidate in exact or _first_match(candidate, patterns)):
            return candidate
    return exact[0] if exact else REFERENCE_TYPE


def _validate_create_stack(name: str) -> None:
    catalog_parameter(name)
    if not name.startswith(CREATE_STACK_PREFIX):
        raise Exit(EXIT_USAGE, f"stack {name!r}: PAI GPU stacks are named {CREATE_STACK_PREFIX}*",
                   hint="Stacks of other names are not managed by PAI; `pai edh desktop create` and the doctor "
                        f"look for {CREATE_STACK_PREFIX}* stacks.")


# ---------------------------------------------------------------------------
# Plans and their execution
# ---------------------------------------------------------------------------

def _catalog_line(doc: dict | None) -> str:
    if not doc:
        return "N = -, N-1 = -"
    current = (doc.get("current") or {}).get("ami_id") or "-"
    previous = (doc.get("previous") or {}).get("ami_id") or "-"
    status = "" if doc.get("status") in (None, "active") else f" ({doc.get('status')})"
    return f"N = {current}, N-1 = {previous}{status}"


def plan_header(command: str, execute: bool) -> str:
    return f"pai edh admin stack {command}" + ("" if execute else " (dry run: nothing is changed; add --execute)")


def apply_plan(inv: AdminInvocation, plan: dict, yes: bool) -> dict:
    """Write the pending marker, run the EDH actions in order, then write the final catalog.

    Without EDH actions no pending marker is needed; without a catalog change (``catalog_changed`` False) the
    catalog is not written, and a plan with ``catalog`` False never touches it.
    """
    stack = plan["stack"]
    inv.confirm(plan.get("question") or
                f"Apply {len(plan['actions'])} EDH change(s) to software stack {stack} and update the catalog?", yes)
    use_catalog = plan.get("catalog", True)
    ssm = inv.aws().client("ssm") if use_catalog else None
    client = inv.client
    original = plan["catalog_before"]
    marker = use_catalog and bool(plan["actions"])
    if marker:
        pending = json.loads(json.dumps(original)) if original else new_catalog(stack)
        pending["pending"] = {"action": plan["action"], "ami_id": plan.get("ami_id"), "started_at": _iso()}
        write_catalog(ssm, stack, pending, exists=original is not None)
    results = []
    action = None
    try:
        for action in plan["actions"]:
            form = action["form"]
            if "virtual_desktop_profile_id" in form and form["virtual_desktop_profile_id"] is None:
                profile_id, _ = find_named(get_profiles(client), "profile_name", action["profile"])
                if profile_id is None:
                    raise Exit(EXIT_EDH, f"profile {action['profile']} was not found after it was created")
                form["virtual_desktop_profile_id"] = str(profile_id)
            message = client.request(action["method"], action["path"], form=form)
            results.append({"action": action["kind"], "message": message if isinstance(message, str) else "ok"})
            inv.note(f"  done: {action['title']}")
    except BaseException as exc:
        if marker:
            try:
                write_catalog(ssm, stack, original or new_catalog(stack), exists=True)
            except Exception:  # noqa: BLE001
                inv.warn(f"the catalog {catalog_parameter(stack)} keeps a pending marker; re-run the command")
        if results:
            inv.warn("EDH was changed partly: " + "; ".join(r["action"] for r in results) +
                     ". Re-run the same command to finish (it skips what is already done).")
        if is_edh_error(exc):
            raise edh_exit(exc, stage=action["kind"] if action else None) from None
        raise
    final = plan["catalog_after"]
    if plan.get("resolve_stack_id"):
        stack_id, item = find_named(get_stacks(client), "stack_name", stack)
        if stack_id is None:
            raise Exit(EXIT_EDH, f"stack {stack} was not found after it was created; check EDH and re-run")
        if final is not None:
            final["software_stack_id"] = stack_id
        plan["stack_id"] = stack_id
    if use_catalog and (marker or plan.get("catalog_changed", True)):
        write_catalog(ssm, stack, final, exists=True if marker else (None if original is None else True))
    return {"results": results, "catalog": final}


def new_profile_types(inv: AdminInvocation, profile_name: str, instance_types: str | None, profiles: dict) -> tuple:
    """``(sizes, left out)`` of a profile that `register` creates.

    --instance-types: those sizes, each with exactly one NVIDIA GPU. A catalog profile with families (``pai-gpu``):
    the single-GPU sizes of the families, checked as `create` checks them (the cluster's allow and deny lists, the
    Region's offerings, the x86_64 architecture), then its fixed sizes and the configured desktop types (instance
    type, fallback and reserved types) that pass the same checks. Any other profile: its fixed sizes and the
    configured types, each with exactly one NVIDIA GPU."""
    known = KNOWN_PROFILES.get(profile_name, {})
    if instance_types or not known.get("families"):
        types = wanted_types(profile_name, instance_types, inv.settings)
        check_single_gpu(inv, types)
        return types, []
    lists = cluster_lists(inv, cluster_config(inv), profiles)
    selection = select_types(inv, families=list(known["families"]), explicit=None, multi_gpu=False, arch=GPU_ARCH,
                             lists=lists, profiles=profiles)
    types, left_out = list(selection["types"]), list(selection["left_out"])
    extra = [t for t in known.get("types", []) if t not in types]
    configured = configured_types(inv.settings) if known.get("with_config_types") else []
    extra += [t for t in configured if t not in types and t not in extra]
    if extra:
        checked = check_types(inv, candidates=extra, families=[], arch=GPU_ARCH, multi_gpu=False, lists=lists,
                              profiles=profiles)
        for itype in extra:
            reasons = checked["problems"].get(itype)
            if reasons:
                left_out.append({"type": itype, "reasons": reasons})
                if itype in configured:
                    inv.warn(f"the configured desktop type {itype} (edh.instanceType, fallback or reserved type) "
                             f"cannot be in profile {profile_name}: {', '.join(reasons)}")
            else:
                types.append(itype)
    return types, left_out


def plan_register(inv: AdminInvocation, stack, ami_id, profile_name, instance_types, subnets, root_size,
                  max_root_size, share_scope, base_os, description, update_profile) -> dict:
    catalog_parameter(stack)
    known = KNOWN_STACKS.get(stack, {})
    profile_name = profile_name or known.get("profile") or DEFAULT_PROFILE
    share_scope = (share_scope or known.get("share_scope") or "project").lower()
    if share_scope not in SHARE_SCOPES:
        raise Exit(EXIT_USAGE, f"--share-scope must be one of {', '.join(SHARE_SCOPES)}")
    if not PROFILE_RE.match(profile_name):
        raise Exit(EXIT_USAGE, f"invalid profile name {profile_name!r}")
    if base_os not in LINUX_BASE_OS:
        raise Exit(EXIT_USAGE, f"--base-os must be one of {', '.join(LINUX_BASE_OS)}")
    if root_size > max_root_size:
        raise Exit(EXIT_USAGE, "--root-size cannot exceed --max-root-size")

    profiles, confirmed = admin_status(inv)
    stacks = get_stacks(inv.client)
    image = describe_pai_image(inv, ami_id, stack)
    ssm = inv.aws().client("ssm")
    catalog = read_catalog(ssm, stack)
    actions, notes = [], []

    profile_id, profile = find_named(profiles, "profile_name", profile_name)
    left_out = []
    if profile is None:
        types, left_out = new_profile_types(inv, profile_name, instance_types, profiles)
        subnet_ids = edh_private_subnets(inv, profiles, subnets)
        actions.append({
            "kind": "create-profile", "method": "POST", "path": PROFILES_PATH,
            "title": f"create VDI profile {profile_name}",
            "form": {"profile_name": profile_name, "pattern_allowed_instance_types": ",".join(types),
                     "allowed_subnet_ids": ",".join(subnet_ids), "max_root_size": str(max_root_size),
                     "description": profile_description(types) if profile_name == DEFAULT_GPU_PROFILE else
                     KNOWN_PROFILES.get(profile_name, {}).get("description", f"PAI desktops ({profile_name})")},
        })
        profile_line = (f"{profile_name} (new): {', '.join(types)}; {len(subnet_ids)} private subnet(s); "
                        f"max root {max_root_size} GiB")
    else:
        types = wanted_types(profile_name, instance_types, inv.settings,
                             allow_empty=bool(KNOWN_PROFILES.get(profile_name, {}).get("families")))
        allowed = [t.strip() for t in str(profile.get("pattern_allowed_instance_types") or "").split(",") if t.strip()]
        missing = [t for t in types if t not in allowed]
        profile_line = f"{profile_name} (id {profile_id}): {', '.join(allowed)}"
        if missing and update_profile:
            check_single_gpu(inv, missing)
            actions.append({
                "kind": "update-profile", "method": "PUT", "path": PROFILES_PATH,
                "title": f"add {', '.join(missing)} to VDI profile {profile_name}",
                "form": {"profile_id": str(profile_id), "pattern_allowed_instance_types": ",".join(allowed + missing),
                         "allowed_subnet_ids": str(profile.get("allowed_subnet_ids") or ""),
                         "max_root_size": str(profile.get("max_root_size") or max_root_size),
                         "description": str(profile.get("description") or "")},
            })
        elif missing:
            inv.warn(f"profile {profile_name} does not allow {', '.join(missing)} (configured desktop types); "
                     "add --update-profile to add them")
        if profile.get("max_root_size") is not None and int(profile["max_root_size"]) < root_size:
            raise Exit(EXIT_USAGE, f"profile {profile_name} allows at most {profile['max_root_size']} GiB, "
                                   f"below --root-size {root_size}")

    stack_id, existing = find_named(stacks, "stack_name", stack)
    entry = catalog_entry(image)
    if existing is not None:
        if existing.get("ami_id") != ami_id:
            raise Exit(EXIT_CONFLICT, f"stack {stack} already exists (id {stack_id}) with {existing.get('ami_id')}",
                       hint=f"Use `pai edh admin stack rollover --stack {stack} --ami {ami_id}`.")
        if (existing.get("share_scope") or "cluster") != share_scope:
            inv.warn(f"stack {stack} has share scope {existing.get('share_scope')}; EDH cannot change it")
        notes.append(f"stack {stack} (id {stack_id}) already uses {ami_id}: no EDH change")
    else:
        actions.append({
            "kind": "create-stack", "method": "POST", "path": STACKS_PATH, "profile": profile_name,
            "title": f"create software stack {stack} ({ami_id})",
            "form": {"stack_name": stack, "ami_id": ami_id, "base_os": base_os, "root_size": str(root_size),
                     "virtual_desktop_profile_id": str(profile_id) if profile_id is not None else None,
                     "launch_tenancy": "default", "share_scope": share_scope,
                     "description": description if description is not None else default_description(image)},
        })
    if not entry["validated"] and share_scope != "none":
        inv.warn(f"{ami_id} has not passed the candidate checks (pai:validated=false); test it on a candidate "
                 "stack (share scope none) before users get it")
    after, dropped = roll_catalog(catalog, stack, entry, live_ami=existing.get("ami_id") if existing else None,
                                  software_stack_id=stack_id, profile=profile_name, share_scope=share_scope)
    project_hint = getattr(inv.settings, "project", None) or "pai"
    if existing is None or not existing.get("project_ids"):
        notes.append(f"attach the stack to EDH project {project_hint} in the EDH admin UI (Projects): a stack "
                     "stays invisible to users until a project lists it")
    if existing is None:
        notes.append("set edh.softwareStackId in config.json to the new stack id (printed after --execute)")
    lines = [
        f"  stack     {stack} ({'new' if existing is None else f'id {stack_id}'}), share scope {share_scope}, "
        f"root {root_size} GiB, base OS {base_os}",
        f"  image     {image_summary(image)}",
        f"  profile   {profile_line}",
    ]
    for number, item in enumerate(left_out):
        lines.append(f"{'  left out  ' if number == 0 else '            '}{item['type']}: {', '.join(item['reasons'])}")
    lines.append(f"  catalog   {catalog_parameter(stack)}: {_catalog_line(catalog)} -> {_catalog_line(after)}")
    return {"action": "register", "stack": stack, "stack_id": stack_id, "ami_id": ami_id, "actions": actions,
            "catalog_before": catalog, "catalog_after": after, "dropped": dropped, "notes": notes,
            "lines": lines, "resolve_stack_id": existing is None, "admin_confirmed": confirmed}


def plan_rollover(inv: AdminInvocation, stack, ami_id, rollback, description) -> dict:
    catalog_parameter(stack)
    if bool(ami_id) == bool(rollback):
        raise Exit(EXIT_USAGE, "pass either --ami AMI_ID or --rollback")
    profiles, confirmed = admin_status(inv)
    stacks = get_stacks(inv.client)
    stack_id, existing = find_named(stacks, "stack_name", stack)
    if existing is None:
        raise Exit(EXIT_NOT_FOUND, f"no active EDH software stack named {stack}",
                   hint=f"Register it first: `pai edh admin stack register --stack {stack} --ami <AMI>`.")
    ssm = inv.aws().client("ssm")
    catalog = read_catalog(ssm, stack)
    if rollback:
        previous = (catalog or {}).get("previous")
        if not previous or not previous.get("ami_id"):
            raise Exit(EXIT_NOT_FOUND, f"no previous version (N-1) recorded for {stack} in {catalog_parameter(stack)}")
        ami_id = previous["ami_id"]
    image = describe_pai_image(inv, ami_id, stack)
    live_ami = existing.get("ami_id")
    if description is None and str(existing.get("description") or "").startswith(DESCRIPTION_PREFIX):
        description = default_description(image)
    actions, notes = [], []
    if live_ami == ami_id:
        notes.append(f"stack {stack} already uses {ami_id}: no EDH change, the catalog is brought in line")
    else:
        actions.append({"kind": "update-stack", "method": "PUT", "path": STACKS_PATH,
                        "title": f"point software stack {stack} at {ami_id} (was {live_ami})",
                        "form": merged_put_form(stack_id, existing, ami_id, description)})
    entry = catalog_entry(image)
    if catalog and (catalog.get("current") or {}).get("ami_id") not in (None, live_ami):
        inv.warn(f"the catalog says N = {(catalog.get('current') or {}).get('ami_id')}, but EDH's stack uses "
                 f"{live_ami}; EDH wins")
    view = stack_view(stack_id, existing, profiles)
    if not entry["validated"] and view["share_scope"] != "none":
        inv.warn(f"{ami_id} has not passed the candidate checks (pai:validated=false)")
    after, dropped = roll_catalog(catalog, stack, entry, live_ami=live_ami, live_entry=_live_entry(inv, live_ami),
                                  software_stack_id=stack_id, profile=view["profile"], share_scope=view["share_scope"])
    for item in dropped:
        notes.append(f"{item.get('ami_id')} is no longer N or N-1; once no desktop needs it, its owner may "
                     f"deregister it: aws ec2 deregister-image --image-id {item.get('ami_id')} --delete-associated-snapshots")
    if actions:
        notes.append("existing desktops keep their AMI; desktops created from now on use the new one")
    lines = [
        f"  stack     {stack} (id {stack_id}), profile {view['profile']}, share scope {view['share_scope']}",
        f"  now       {live_ami}",
        f"  new       {image_summary(image)}" + (" (rollback to N-1)" if rollback else ""),
        f"  catalog   {catalog_parameter(stack)}: {_catalog_line(catalog)} -> {_catalog_line(after)}",
    ]
    return {"action": "rollback" if rollback else "rollover", "stack": stack, "stack_id": stack_id, "ami_id": ami_id,
            "actions": actions, "catalog_before": catalog, "catalog_after": after, "dropped": dropped,
            "notes": notes, "lines": lines, "admin_confirmed": confirmed}


def plan_retire(inv: AdminInvocation, stack, with_profile) -> dict:
    catalog_parameter(stack)
    profiles, confirmed = admin_status(inv)
    stacks = get_stacks(inv.client)
    stack_id, existing = find_named(stacks, "stack_name", stack)
    ssm = inv.aws().client("ssm")
    catalog = read_catalog(ssm, stack)
    actions, notes = [], []
    if existing is not None:
        actions.append({"kind": "delete-stack", "method": "DELETE", "path": STACKS_PATH,
                        "title": f"deactivate software stack {stack} (id {stack_id})",
                        "form": {"software_stack_id": str(stack_id)}})
        notes.append("desktops already created from this stack keep running; new desktops cannot use it")
    elif catalog is None:
        notes.append(f"no active EDH software stack and no catalog entry named {stack}: nothing to do")
        return {"action": "retire", "stack": stack, "stack_id": None, "ami_id": None, "actions": [],
                "catalog_before": None, "catalog_after": None, "dropped": [], "notes": notes,
                "lines": [f"  stack     {stack} (not found)"], "nothing_to_do": True, "admin_confirmed": confirmed}
    else:
        notes.append(f"no active EDH software stack named {stack}: nothing to deactivate in EDH")
    if with_profile and existing is not None:
        profile_id = existing.get("virtual_desktop_profile_id")
        profile = profiles.get(profile_id) or {}
        others = [s.get("stack_name") for i, s in stacks.items()
                  if i != stack_id and s.get("virtual_desktop_profile_id") == profile_id]
        if profile_id == 1 or profile.get("profile_name") == "default":
            notes.append("EDH's default profile is never deleted")
        elif others:
            notes.append(f"profile {profile.get('profile_name')} is still used by {', '.join(others)}: kept")
        else:
            actions.append({"kind": "delete-profile", "method": "DELETE", "path": PROFILES_PATH,
                            "title": f"deactivate VDI profile {profile.get('profile_name')} (id {profile_id})",
                            "form": {"profile_id": str(profile_id)}})
    after = json.loads(json.dumps(catalog)) if catalog else new_catalog(stack)
    after.pop("pending", None)
    if after.get("status") != "retired":
        after["status"] = "retired"
        after["retired_at"] = _iso()
    if stack_id is not None:
        after["software_stack_id"] = stack_id
    lines = [
        f"  stack     {stack}" + (f" (id {stack_id}, {existing.get('ami_id')})" if existing is not None else " (not active)"),
        f"  catalog   {catalog_parameter(stack)}: {_catalog_line(catalog)} -> {_catalog_line(after)}",
    ]
    nothing = not actions and catalog is not None and catalog.get("status") == "retired"
    return {"action": "retire", "stack": stack, "stack_id": stack_id, "ami_id": None, "actions": actions,
            "catalog_before": catalog, "catalog_after": after, "dropped": [], "notes": notes, "lines": lines,
            "nothing_to_do": nothing, "admin_confirmed": confirmed}


def run_plan(inv: AdminInvocation, plan: dict, execute: bool, yes: bool) -> tuple:
    lines = [plan_header(plan["action"] if plan["action"] != "rollback" else "rollover --rollback", execute)]
    lines += plan["lines"]
    steps = [a["title"] + f"  ({a['method']} {a['path']})" for a in plan["actions"]]
    if not plan.get("nothing_to_do"):
        steps.append(f"write the version catalog {catalog_parameter(plan['stack'])}")
    lines.append("Steps:" if steps else "Steps: none")
    lines += [f"  {i}. {s}" for i, s in enumerate(steps, 1)]
    data = {
        "stack": plan["stack"], "stack_id": plan["stack_id"], "action": plan["action"], "ami_id": plan["ami_id"],
        "dry_run": not execute,
        "edh_changes": [{"kind": a["kind"], "method": a["method"], "path": a["path"],
                         "fields": sorted(k for k, v in a["form"].items() if v is not None)} for a in plan["actions"]],
        "catalog_parameter": catalog_parameter(plan["stack"]),
        "catalog_before": plan["catalog_before"],
        "catalog_after": plan["catalog_after"],
        "dropped": plan["dropped"],
        "notes": plan["notes"],
    }
    if execute and not plan.get("nothing_to_do"):
        require_confirmed_admin(inv, plan.get("admin_confirmed"))
        if not inv.json:
            for line in lines:
                click.echo(line, err=True)
        outcome = apply_plan(inv, plan, yes)
        data.update({"stack_id": plan["stack_id"], "results": outcome["results"], "catalog_after": outcome["catalog"]})
        lines = [f"{plan['stack']}: {len(plan['actions'])} EDH change(s) applied; catalog "
                 f"{catalog_parameter(plan['stack'])}: {_catalog_line(outcome['catalog'])}"]
        if plan["stack_id"] is not None:
            lines.append(f"EDH software stack id: {plan['stack_id']}")
    elif not plan.get("nothing_to_do") and plan.get("admin_confirmed") is not True:
        inv.warn(f"{_unconfirmed_text(inv)}: the same command with --execute would be refused")
    if plan["notes"]:
        lines.append("Notes:")
        lines += [f"  - {n}" for n in plan["notes"]]
    return data, lines


# ---------------------------------------------------------------------------
# create: the plan and its execution
# ---------------------------------------------------------------------------

def plan_create(inv: AdminInvocation, *, from_image, from_base, stack, profile_name, families, multi_gpu,
                instance_types, subnets, root_size, max_root_size, share_scope, description) -> dict:
    # 1. Options (no network yet).
    if bool(from_image) == bool(from_base):
        raise Exit(EXIT_USAGE, "pass exactly one of --from-image latest|AMI_ID and --from-base ubuntu2404")
    if from_image and from_image != "latest" and not AMI_RE.match(from_image):
        raise Exit(EXIT_USAGE, f"--from-image takes latest or an AMI id, not {from_image!r}")
    if instance_types and families:
        raise Exit(EXIT_USAGE, "pass --instance-types or --families, not both")
    profile_name = profile_name or DEFAULT_GPU_PROFILE
    if not PROFILE_RE.match(profile_name):
        raise Exit(EXIT_USAGE, f"invalid profile name {profile_name!r}")
    if profile_name == "default":
        raise Exit(EXIT_USAGE, "EDH's default VDI profile is never changed by PAI; choose another --profile")
    family_list = parse_families(families) if families else list(DEFAULT_GPU_FAMILIES)
    explicit = parse_exact_types(instance_types) if instance_types else None
    subnet_list = parse_subnets(subnets) if subnets else None
    if stack:
        _validate_create_stack(stack)
    if root_size is not None and max_root_size is not None and root_size > max_root_size:
        raise Exit(EXIT_USAGE, "--root-size cannot exceed --max-root-size")

    # 2. The admin token and EDH's catalog (read only).
    profiles, confirmed = admin_status(inv)
    stacks = get_stacks(inv.client)

    # 3. The source image, and EDH's configuration in SSM (read only). A PAI image needs AWS, so its reads come
    #    first and stop the command when AWS cannot be used; EDH's base image also works without AWS.
    if from_image:
        ami_id = latest_pai_image(inv, stack) if from_image == "latest" else from_image
        image = describe_pai_image(inv, ami_id, stack)
        stack = stack or tag_dict(image.get("Tags"))["pai:stack"]
        _validate_create_stack(stack)
        check_ubuntu2404(inv, image)
        entry = catalog_entry(image)
        ami_root = root_volume_gb(image)
        source = {"kind": "image", "ami_id": ami_id, "family": tag_dict(image.get("Tags")).get("pai:stack"),
                  "validated": entry["validated"]}
        source_line = f"  source    PAI image {image_summary(image)}"
        generated_description = default_description(image)
        default_root = DEFAULT_ROOT_SIZE
        config = cluster_config(inv)
    else:
        config = cluster_config(inv)
        base = edh_base_image(stacks, from_base, config)
        ami_id = base["ami_id"]
        stack = stack or BASE_STACK_NAMES[from_base]
        _validate_create_stack(stack)
        image = describe_base_image(inv, ami_id)
        entry = catalog_entry(image) if image else {"ami_id": ami_id, "name": None, "created": None,
                                                    "recipe_version": None, "isaac_sim": None, "isaac_lab": None,
                                                    "driver": None, "validated": False}
        ami_root = root_volume_gb(image)
        source = {"kind": "base", "base_os": from_base, "ami_id": ami_id, "found_in": base["source"]}
        source_line = (f"  source    EDH base image {ami_id} ({base['source']}): Ubuntu 24.04, {GPU_ARCH}, "
                       "no PAI software")
        generated_description = base_description(ami_id)
        default_root = 0
    arch = GPU_ARCH

    stack_id, existing = find_named(stacks, "stack_name", stack)
    if existing is not None and existing.get("created_by") == EDH_INSTALLER:
        raise Exit(EXIT_USAGE, f"stack {stack} is one of EDH's default stacks; PAI never changes them",
                   hint="Choose another --stack name.")

    # 4. The PAI GPU profile: instance sizes (every one checked), subnets and maximum root size.
    profile_id, profile = find_named(profiles, "profile_name", profile_name)
    lists = cluster_lists(inv, config, profiles)
    current_types = _csv(profile.get("pattern_allowed_instance_types")) if profile else []
    if profile is not None and explicit is None and not families and not multi_gpu:
        selection = review_kept_types(inv, profile_name, current_types, arch=arch, lists=lists, profiles=profiles)
    else:
        selection = select_types(inv, families=family_list, explicit=explicit, multi_gpu=multi_gpu, arch=arch,
                                 lists=lists, profiles=profiles)
    types = selection["types"]
    multi = [t for t in types if (selection["facts"].get(t) or {}).get("gpus", 1) > 1]
    for configured in configured_types(inv.settings):
        if configured not in types:
            inv.warn(f"the configured desktop type {configured} (edh.instanceType, fallback or reserved type) is not "
                     f"in profile {profile_name}; desktops of that type cannot use stack {stack}")

    private = cluster_private_subnets(config, profiles)
    current_subnets = _csv(profile.get("allowed_subnet_ids")) if profile else []
    if subnet_list is not None:
        outside = [s for s in subnet_list if private and s not in private]
        if outside:
            raise Exit(EXIT_USAGE, f"not one of EDH's private subnets: {', '.join(outside)}",
                       hint="EDH accepts only the subnets of /edh/<cluster_id>/configuration/PrivateSubnets.")
        desired_subnets = subnet_list
    elif profile is not None:
        desired_subnets = current_subnets
        outside = [s for s in current_subnets if private and s not in private]
        if outside:
            inv.warn(f"profile {profile_name} allows subnets that are not EDH private subnets: {', '.join(outside)}")
    else:
        if not private:
            raise Exit(EXIT_USAGE, "cannot determine EDH's private subnets for the new profile; pass --subnets",
                       hint="Use the subnet ids of /edh/<cluster_id>/configuration/PrivateSubnets.")
        desired_subnets = private
    left_out_subnets = [s for s in private if s not in desired_subnets]
    if left_out_subnets:
        inv.warn(f"profile {profile_name} leaves out EDH's private subnets {', '.join(left_out_subnets)}: EDH puts "
                 "each new desktop into one of its private subnets at random and refuses the desktop when the "
                 "profile does not list that subnet (pass --subnets with all of them to avoid this)")
    reserved_subnet = (getattr(inv.settings, "reserved", None) or {}).get("subnet_id")
    if reserved_subnet and reserved_subnet not in desired_subnets:
        inv.warn(f"the reserved desktops' subnet {reserved_subnet} (edh.reserved.subnetId) is not in profile "
                 f"{profile_name}")

    current_max = int(profile.get("max_root_size") or 0) if profile else None
    desired_max = max_root_size if max_root_size is not None else (current_max if profile else DEFAULT_MAX_ROOT_SIZE)

    # 5. The stack's root size: EDH raises a smaller minimum to the image's root volume, so the plan does too.
    if root_size is not None:
        desired_root = root_size
    elif existing is not None:
        desired_root = int(existing.get("ami_root_disk_size") or 0)
    else:
        desired_root = default_root
    if desired_root and ami_root and desired_root < ami_root:
        desired_root = ami_root
    if desired_root > desired_max:
        raise Exit(EXIT_USAGE, f"the stack's root size of {desired_root} GiB exceeds the profile's maximum of "
                               f"{desired_max} GiB", hint="Pass --max-root-size or a smaller --root-size.")

    # 6. EDH changes, in order: the profile, then the stack bound to it.
    actions, notes = [], []
    if profile is None:
        form = {"profile_name": profile_name, "pattern_allowed_instance_types": ",".join(types),
                "allowed_subnet_ids": ",".join(desired_subnets), "max_root_size": str(desired_max),
                "description": profile_description(types)}
        actions.append({"kind": "create-profile", "method": "POST", "path": PROFILES_PATH, "profile": profile_name,
                        "title": f"create VDI profile {profile_name} ({len(types)} instance sizes)", "form": form})
        profile_line = (f"  profile   {profile_name} (new): {', '.join(types)}; {len(desired_subnets)} subnet(s); "
                        f"max root {desired_max} GiB")
    else:
        changes = []
        added = [t for t in types if t not in current_types]
        removed = [t for t in current_types if t not in types]
        if added:
            changes.append("add " + ", ".join(added))
        if removed:
            changes.append("remove " + ", ".join(removed))
        if set(desired_subnets) != set(current_subnets):
            changes.append(f"subnets {len(current_subnets)} -> {len(desired_subnets)}: {', '.join(desired_subnets)}")
        if desired_max != current_max:
            changes.append(f"max root {current_max} -> {desired_max} GiB")
        profile_desc = str(profile.get("description") or "")
        if (added or removed) and (not profile_desc or profile_desc.startswith(PROFILE_DESCRIPTION_PREFIX)):
            profile_desc = profile_description(types)
        if changes:
            users = sorted(str(s.get("stack_name")) for s in stacks.values()
                           if s.get("virtual_desktop_profile_id") == profile_id and s.get("stack_name") != stack)
            if users:
                inv.warn(f"profile {profile_name} is also used by {', '.join(users)}; the change applies to them too")
            actions.append({"kind": "update-profile", "method": "PUT", "path": PROFILES_PATH, "profile": profile_name,
                            "title": f"update VDI profile {profile_name}: " + "; ".join(changes),
                            "form": {"profile_id": str(profile_id), "pattern_allowed_instance_types": ",".join(types),
                                     "allowed_subnet_ids": ",".join(desired_subnets),
                                     "max_root_size": str(desired_max), "description": profile_desc}})
        profile_line = (f"  profile   {profile_name} (id {profile_id}): {', '.join(types)}; "
                        f"{len(desired_subnets)} subnet(s); max root {desired_max} GiB"
                        + ("" if changes else "; unchanged"))

    known_scope = KNOWN_STACKS.get(stack, {}).get("share_scope")
    wanted_scope = share_scope or known_scope or ("none" if stack.endswith("-candidate") else "project")
    if existing is None:
        actions.append({
            "kind": "create-stack", "method": "POST", "path": STACKS_PATH, "profile": profile_name,
            "title": f"create software stack {stack} ({ami_id}) on VDI profile {profile_name}",
            "form": {"stack_name": stack, "ami_id": ami_id, "base_os": GPU_BASE_OS, "root_size": str(desired_root),
                     "virtual_desktop_profile_id": str(profile_id) if profile_id is not None else None,
                     "launch_tenancy": "default", "share_scope": wanted_scope,
                     "description": description if description is not None else generated_description},
        })
        scope_now = wanted_scope
        stack_line = (f"  stack     {stack} (new), share scope {wanted_scope}, root {desired_root} GiB"
                      f"{' (EDH cluster minimum)' if desired_root == 0 else ''}, base OS {GPU_BASE_OS}, {arch}")
    else:
        scope_now = existing.get("share_scope") or "cluster"
        if share_scope and share_scope != scope_now:
            inv.warn(f"stack {stack} has share scope {scope_now}; EDH cannot change it after creation")
        changes = []
        if existing.get("ami_id") != ami_id:
            changes.append(f"AMI {existing.get('ami_id')} -> {ami_id}")
        if existing.get("ami_base_os") != GPU_BASE_OS:
            changes.append(f"base OS {existing.get('ami_base_os')} -> {GPU_BASE_OS}")
        if int(existing.get("ami_root_disk_size") or 0) != desired_root:
            changes.append(f"root {existing.get('ami_root_disk_size')} -> {desired_root} GiB")
        if profile_id is None or existing.get("virtual_desktop_profile_id") != profile_id:
            old_id = existing.get("virtual_desktop_profile_id")
            old = (profiles.get(old_id) or {}).get("profile_name") or old_id
            changes.append(f"VDI profile {old} -> {profile_name}")
            if old_id != 1 and old != "default" and not any(
                    i != stack_id and s.get("virtual_desktop_profile_id") == old_id for i, s in stacks.items()):
                notes.append(f"VDI profile {old} serves no other stack after this change; EDH keeps it")
        current_desc = str(existing.get("description") or "")
        if description is not None:
            new_desc = description
        elif existing.get("ami_id") != ami_id and (not current_desc or current_desc.startswith(DESCRIPTION_PREFIX)):
            new_desc = generated_description
        else:
            new_desc = current_desc
        if new_desc != current_desc:
            changes.append("description")
        if changes:
            actions.append({"kind": "update-stack", "method": "PUT", "path": STACKS_PATH, "profile": profile_name,
                            "title": f"update software stack {stack}: " + "; ".join(changes),
                            "form": stack_put_form(stack_id, existing, ami_id=ami_id, base_os=GPU_BASE_OS,
                                                   root_size=desired_root, profile_id=profile_id,
                                                   description=new_desc)})
            if existing.get("hardware_profile_id") is not None:
                notes.append(f"the stack keeps its hardware profile (id {existing['hardware_profile_id']}): the "
                             "update sends it again, because EDH clears what an update does not send")
            if existing.get("ami_id") != ami_id:
                notes.append("existing desktops keep their AMI; desktops created from now on use the new one")
        stack_line = (f"  stack     {stack} (id {stack_id}), share scope {scope_now}, root {desired_root} GiB, "
                      f"base OS {GPU_BASE_OS}, {arch}" + ("" if changes else "; unchanged"))

    # 7. The version catalog. A PAI image needs it; for EDH's base image it is skipped when AWS cannot be used.
    before = after = None
    dropped = []
    if from_base:
        found = inv.aws_optional(f"the version catalog {catalog_parameter(stack)}",
                                 lambda: (read_catalog(inv.aws().client("ssm"), stack),))
        use_catalog = found is not None
        before = found[0] if found else None
    else:
        use_catalog = True
        before = read_catalog(inv.aws().client("ssm"), stack)
    if use_catalog:
        live_ami = existing.get("ami_id") if existing else None
        live_entry = _live_entry(inv, live_ami) if live_ami and live_ami != ami_id else None
        after, dropped = roll_catalog(before, stack, entry, live_ami=live_ami, live_entry=live_entry,
                                      software_stack_id=stack_id, profile=profile_name, share_scope=scope_now)
    else:
        notes.append(f"the version catalog {catalog_parameter(stack)} is not written (AWS cannot be used)")
    catalog_changed = use_catalog and after != before
    for item in dropped:
        notes.append(f"{item.get('ami_id')} is no longer N or N-1; once no desktop needs it, its owner may "
                     f"deregister it: aws ec2 deregister-image --image-id {item.get('ami_id')} --delete-associated-snapshots")

    # 8. Warnings and notes for the admin and the engineers.
    if source["kind"] == "image" and not entry["validated"] and scope_now != "none":
        inv.warn(f"{ami_id} has not passed the candidate checks (pai:validated=false); test it on a candidate "
                 "stack (share scope none) before users get it")
    if source["kind"] == "base":
        notes.append("desktops from EDH's base image get EDH's NVIDIA GRID driver at their first start (a longer "
                     "first boot) and no PAI software")
    if multi:
        notes.append(f"multi-GPU sizes {', '.join(multi)}: EDH never idle-stops multi-GPU desktops, and the display "
                     "uses the first GPU only")
    if any(family_of(t) == "g7" for t in types):
        notes.append("g7 desktops need the cluster's NVIDIA GRID driver pin at 20.1 or later (EDH installs the driver)")
    project_hint = getattr(inv.settings, "project", None) or "pai"
    if existing is None or not existing.get("project_ids"):
        notes.append(f"attach the stack to EDH project {project_hint} in the EDH admin UI (Projects): a stack "
                     "stays invisible to users until a project lists it")

    checks = {"facts": selection.get("facts_source"), "allow_list": lists.get("allow_source"),
              "deny_list": lists.get("deny_source"), "region": selection.get("region_source"), "architecture": arch,
              "gpus": "one or more whole NVIDIA GPUs" if (multi_gpu or multi) else "exactly one whole NVIDIA GPU"}
    lines = [source_line, stack_line, profile_line]
    lines.append("  checks    " + "; ".join(f"{label} {value or 'not checked'}" for label, value in (
        ("allow list:", checks["allow_list"]), ("deny list:", checks["deny_list"]), ("Region:", checks["region"]),
        ("GPUs:", f"{checks['gpus']} ({checks['facts'] or 'kept as they are'})"),
        ("architecture:", arch))))
    for number, item in enumerate(selection["left_out"]):
        label = "  left out  " if number == 0 else "            "
        lines.append(f"{label}{item['type']}: {', '.join(item['reasons'])}")
    if use_catalog:
        lines.append(f"  catalog   {catalog_parameter(stack)}: {_catalog_line(before)} -> {_catalog_line(after)}"
                     + ("" if catalog_changed else " (unchanged)"))
    return {"action": "create", "stack": stack, "stack_id": stack_id, "ami_id": ami_id, "actions": actions,
            "catalog": use_catalog, "catalog_before": before, "catalog_after": after,
            "catalog_changed": catalog_changed, "dropped": dropped, "notes": notes, "lines": lines,
            "resolve_stack_id": existing is None, "admin_confirmed": confirmed, "profile": profile_name,
            "profile_id": profile_id, "types": types, "left_out": selection["left_out"], "kept_types": selection["kept"],
            "subnets": desired_subnets, "max_root_size": desired_max, "root_size": desired_root, "arch": arch,
            "source": source, "checks": checks, "share_scope": scope_now,
            "engineer_type": engineer_type(types, inv.settings),
            "question": f"Apply {len(actions)} EDH change(s) for software stack {stack} and VDI profile "
                        f"{profile_name}" + (" and update the catalog?" if use_catalog else "?")}


def _payload_lines(action: dict) -> list:
    lines = []
    for key, value in action["form"].items():
        shown = value if value is not None else f"<id of VDI profile {action.get('profile')} once it exists>"
        lines.append(f"       {key}={shown}")
    return lines


def verify_created(inv: AdminInvocation, plan: dict) -> tuple:
    """Read EDH back: the stack is bound to the profile, and EDH knows every size for the stack's architecture."""
    client = inv.client
    profile_id, profile = find_named(get_profiles(client), "profile_name", plan["profile"])
    stack_id, stack = find_named(get_stacks(client), "stack_name", plan["stack"])
    if profile is None or stack is None:
        raise Exit(EXIT_EDH, f"EDH does not show stack {plan['stack']} and profile {plan['profile']} after the "
                             "change; check EDH and re-run")
    if stack.get("virtual_desktop_profile_id") != profile_id:
        inv.warn(f"stack {plan['stack']} uses profile id {stack.get('virtual_desktop_profile_id')}, not "
                 f"{plan['profile']} (id {profile_id}); re-run the command")
    known = profile_types_for_arch(profile, plan["arch"])
    missing = [t for t in plan["types"] if known is not None and t not in known]
    if missing:
        inv.warn(f"EDH does not list {', '.join(missing)} for {plan['arch']} desktops in profile {plan['profile']} "
                 "(its own instance-type lookup in the Region did not find them): desktops cannot use them")
    return stack_id, profile_id, missing


def _edh_changes(plan: dict) -> list:
    """The EDH calls of a plan with their exact payloads (a profile id that only exists once the profile is
    created is null until the call is made)."""
    return [{"kind": a["kind"], "method": a["method"], "path": a["path"], "title": a["title"],
             "fields": sorted(a["form"]), "payload": dict(a["form"]),
             "resolved_when_applied": sorted(k for k, v in a["form"].items() if v is None)}
            for a in plan["actions"]]


def run_create(inv: AdminInvocation, plan: dict, dry_run: bool, yes: bool) -> tuple:
    stack, profile = plan["stack"], plan["profile"]
    writes = bool(plan["actions"]) or plan["catalog_changed"]
    lines = ["pai edh admin stack create" + (" (dry run: nothing is changed)" if dry_run else "")]
    lines += plan["lines"]
    steps = []
    for number, action in enumerate(plan["actions"], 1):
        steps.append(f"  {number}. {action['title']}  ({action['method']} {action['path']})")
        steps += _payload_lines(action)
    if plan["catalog_changed"]:
        steps.append(f"  {len(plan['actions']) + 1}. write the version catalog {catalog_parameter(stack)}")
    lines.append("Steps:" if steps else "Steps: none (EDH and the catalog already match)")
    lines += steps
    command = f"pai edh desktop create --stack {stack} --instance-type {plan['engineer_type']} --name isaac01"
    data = {
        "stack": stack, "stack_id": plan["stack_id"], "profile": profile, "profile_id": plan["profile_id"],
        "action": "create", "ami_id": plan["ami_id"], "source": plan["source"], "dry_run": dry_run,
        "instance_types": plan["types"], "kept_instance_types": plan["kept_types"], "left_out": plan["left_out"],
        "subnets": plan["subnets"], "max_root_size": plan["max_root_size"], "root_size": plan["root_size"],
        "share_scope": plan["share_scope"], "checks": plan["checks"],
        "edh_changes": _edh_changes(plan),
        "catalog": plan["catalog"],
        "catalog_parameter": catalog_parameter(stack),
        "catalog_before": plan["catalog_before"], "catalog_after": plan["catalog_after"],
        "catalog_changed": plan["catalog_changed"], "dropped": plan["dropped"], "notes": plan["notes"],
        "changed": False, "engineer_command": command,
    }
    if dry_run:
        if writes and plan["admin_confirmed"] is not True:
            inv.warn(f"{_unconfirmed_text(inv)}: the same command without --dry-run would be refused")
        if plan["stack_id"] is not None:
            lines.append(f"EDH software stack id: {plan['stack_id']} ({stack})")
        lines.append("Engineers create desktops, once this is applied, with:" if writes else
                     "Engineers create desktops with:")
    elif writes:
        require_confirmed_admin(inv, plan["admin_confirmed"])
        if not inv.json:
            for line in lines:
                click.echo(line, err=True)
        outcome = apply_plan(inv, plan, yes)
        stack_id, profile_id, missing = verify_created(inv, plan)
        data.update({"stack_id": stack_id, "profile_id": profile_id, "results": outcome["results"],
                     "catalog_after": outcome["catalog"], "changed": True, "unknown_to_edh": missing,
                     "edh_changes": _edh_changes(plan)})
        lines = [f"{stack}: {len(plan['actions'])} EDH change(s) applied"
                 + (f"; catalog {catalog_parameter(stack)}: {_catalog_line(outcome['catalog'])}"
                    if plan["catalog"] else "")]
        lines.append(f"EDH software stack id: {stack_id} ({stack}), VDI profile {profile} (id {profile_id})")
        lines.append("Engineers create desktops with:")
    else:
        lines = [f"{stack} (id {plan['stack_id']}) and VDI profile {profile} (id {plan['profile_id']}) already match: "
                 "nothing was changed",
                 f"EDH software stack id: {plan['stack_id']}",
                 "Engineers create desktops with:"]
    lines.append(f"  {command}")
    if plan["notes"]:
        lines.append("Notes:")
        lines += [f"  - {n}" for n in plan["notes"]]
    return data, lines


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@click.group(name="stack")
def stack_group():
    """GPU software stacks and the PAI GPU profile (EDH admins, with their own admin token; optional).

    \b
    pai edh admin stack create --from-base ubuntu2404 [--dry-run]   early tests: EDH's Ubuntu 24.04 base
    pai edh admin stack create --from-image latest [--dry-run]      the newest baked PAI image
    pai edh admin stack create --from-image AMI_ID [--families g6e,g7] [--multi-gpu] [--dry-run]
    pai edh admin stack register --ami AMI_ID [--stack pai-isaacsim6] [--execute]
    pai edh admin stack rollover --ami AMI_ID [--stack pai-isaacsim6] [--execute]
    pai edh admin stack rollover --rollback   [--stack pai-isaacsim6] [--execute]
    pai edh admin stack retire --stack NAME [--with-profile] [--execute]
    pai edh admin stack status
    pai edh admin stack scope                 the token scope these commands need
    """


def _admin_group(group: click.Group) -> click.Group:
    admin = group.commands.get("admin")
    if admin is None:
        @click.group(name="admin")
        def admin():
            """EDH admin commands (they run with an EDH admin's own token)."""
        group.add_command(admin)
    if not isinstance(admin, click.Group):  # pragma: no cover - another module registered a plain command
        raise click.ClickException("`pai edh admin` is not a command group")
    return admin


def register(group: click.Group) -> None:
    """Add `admin stack` to the `pai edh` group (the `admin` group is shared with other modules)."""
    _admin_group(group).add_command(stack_group)


def _stack_option(default=DEFAULT_STACK):
    return click.option("--stack", "stack", default=default, show_default=bool(default),
                        help="EDH software stack name.")


def _execute_options(f):
    f = click.option("--yes", is_flag=True, help="Do not ask for confirmation.")(f)
    f = click.option("--execute", is_flag=True, help="Apply the changes. Without it the command is a dry run.")(f)
    return f


@stack_group.command("create")
@click.option("--from-image", "from_image", default=None, metavar="latest|AMI_ID",
              help="A PAI-baked image: latest (the newest available one here) or an AMI id.")
@click.option("--from-base", "from_base", type=click.Choice(sorted(BASE_STACK_NAMES)), default=None,
              help="EDH's own Ubuntu 24.04 x86_64 base image (from EDH's default stacks), for early tests.")
@click.option("--stack", default=None,
              help="Stack name, pai-* (default: the image family such as pai-isaacsim6; pai-ubuntu2404 for "
                   "--from-base).")
@click.option("--profile", "profile_name", default=DEFAULT_GPU_PROFILE, show_default=True,
              help="The PAI GPU VDI profile the stack uses.")
@click.option("--families", default=None,
              help="GPU instance families of the profile, comma separated [default: g6e,g7; an existing profile "
                   "keeps its sizes unless --families, --multi-gpu or --instance-types is given].")
@click.option("--multi-gpu", is_flag=True, help="Also allow the multi-GPU sizes of the families.")
@click.option("--instance-types", default=None, help="Exact sizes instead of --families, comma separated.")
@click.option("--subnets", default=None,
              help="Allowed subnets, comma separated: EDH private subnets only (default: all of them; an existing "
                   "profile keeps its own).")
@click.option("--root-size", type=click.IntRange(0, 16000), default=None,
              help="Minimum root volume of desktops in GiB (default: 512 for PAI images, 0 = EDH's cluster minimum "
                   "for --from-base; an existing stack keeps its own).")
@click.option("--max-root-size", type=click.IntRange(1, 16000), default=None,
              help="Largest root volume the profile allows, in GiB (default: 1000 for a new profile).")
@click.option("--share-scope", type=click.Choice(SHARE_SCOPES), default=None,
              help="DCV session sharing scope, fixed at creation (default: project; none for *-candidate stacks).")
@click.option("--description", default=None, help="Stack description shown to users (default: generated).")
@click.option("--dry-run", is_flag=True, help="Print the plan with the exact EDH API payloads; change nothing.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@json_option
@click.pass_context
def create_cmd(ctx, from_image, from_base, stack, profile_name, families, multi_gpu, instance_types, subnets,
               root_size, max_root_size, share_scope, description, dry_run, yes, as_json):
    """Create or update a GPU software stack and the PAI GPU profile in one idempotent step.

    \b
    The stack is Ubuntu 24.04 x86_64: a PAI-baked image (--from-image) or EDH's own base image
    (--from-base ubuntu2404, for early tests). The profile allows exact sizes only; by default the
    single-GPU sizes of g6e and g7. Each size is checked against the cluster's allow and deny lists, the
    Region's offerings and the stack's x86_64 architecture. The stack is bound to the profile. Nothing is
    written when EDH and the version catalog already match; --dry-run prints the EDH API payloads.

    \b
    Examples:
      pai edh admin stack create --from-base ubuntu2404 --dry-run
      pai edh admin stack create --from-image latest --yes
      pai edh admin stack create --from-image latest --families g7 --multi-gpu
    """
    inv = AdminInvocation(ctx, "admin.stack.create", as_json)
    inv.execute(lambda: run_create(inv, plan_create(
        inv, from_image=from_image, from_base=from_base, stack=stack, profile_name=profile_name, families=families,
        multi_gpu=multi_gpu, instance_types=instance_types, subnets=subnets, root_size=root_size,
        max_root_size=max_root_size, share_scope=share_scope, description=description), dry_run, yes))


@stack_group.command("register")
@_stack_option()
@click.option("--ami", "ami_id", required=True, help="Baked PAI image (pai edh image list).")
@click.option("--profile", "profile_name", default=None,
              help="VDI profile (default: the stack's catalog profile; pai-gpu, the single-GPU g6e and g7 sizes).")
@click.option("--instance-types", default=None, help="Exact sizes for a new profile, comma separated.")
@click.option("--subnets", default=None, help="Subnets for a new profile (default: EDH's private subnets).")
@click.option("--root-size", type=click.IntRange(0, 16000), default=DEFAULT_ROOT_SIZE, show_default=True,
              help="Minimum root volume of desktops in GiB (0: EDH's cluster minimum).")
@click.option("--max-root-size", type=click.IntRange(1, 16000), default=DEFAULT_MAX_ROOT_SIZE, show_default=True,
              help="Largest root volume a new profile allows, in GiB.")
@click.option("--share-scope", type=click.Choice(SHARE_SCOPES), default=None,
              help="DCV session sharing scope (fixed at creation; default project, none for candidate stacks).")
@click.option("--base-os", default=DEFAULT_BASE_OS, show_default=True, help="EDH base OS key of the image.")
@click.option("--description", default=None, help="Stack description shown to users (default: the versions).")
@click.option("--update-profile", is_flag=True, help="Add missing configured sizes to an existing profile.")
@_execute_options
@json_option
@click.pass_context
def register_cmd(ctx, stack, ami_id, profile_name, instance_types, subnets, root_size, max_root_size, share_scope,
                 base_os, description, update_profile, execute, yes, as_json):
    """Create the software stack (and its VDI profile) for a baked PAI image (see also `create`)."""
    inv = AdminInvocation(ctx, "admin.stack.register", as_json)
    inv.execute(lambda: run_plan(inv, plan_register(
        inv, stack, ami_id, profile_name, instance_types, subnets, root_size, max_root_size, share_scope, base_os,
        description, update_profile), execute, yes))


@stack_group.command("rollover")
@_stack_option()
@click.option("--ami", "ami_id", default=None, help="New AMI for the stack (becomes N; the current one N-1).")
@click.option("--rollback", is_flag=True, help="Go back to the previous AMI (N-1) recorded in the catalog.")
@click.option("--description", default=None, help="New stack description (default: kept, or regenerated if generated).")
@_execute_options
@json_option
@click.pass_context
def rollover_cmd(ctx, stack, ami_id, rollback, description, execute, yes, as_json):
    """Point a software stack at a new AMI (or back at N-1), keeping all its other settings."""
    inv = AdminInvocation(ctx, "admin.stack.rollover", as_json)
    inv.execute(lambda: run_plan(inv, plan_rollover(inv, stack, ami_id, rollback, description), execute, yes))


@stack_group.command("retire")
@_stack_option(default=None)
@click.option("--with-profile", is_flag=True, help="Also deactivate the stack's VDI profile if nothing else uses it.")
@_execute_options
@json_option
@click.pass_context
def retire_cmd(ctx, stack, with_profile, execute, yes, as_json):
    """Deactivate a software stack in EDH and mark it retired in the catalog."""
    inv = AdminInvocation(ctx, "admin.stack.retire", as_json)

    def run():
        if not stack:
            raise Exit(EXIT_USAGE, "pass --stack NAME (retire never assumes a default)")
        return run_plan(inv, plan_retire(inv, stack, with_profile), execute, yes)

    inv.execute(run)


@stack_group.command("status")
@_stack_option(default=None)
@json_option
@click.pass_context
def status_cmd(ctx, stack, as_json):
    """Read-only: PAI software stacks in EDH next to their version catalog."""
    inv = AdminInvocation(ctx, "admin.stack.status", as_json)

    def run():
        profiles = require_admin(inv)
        stacks = get_stacks(inv.client)
        catalogs = read_catalogs(inv.aws().client("ssm"))
        names = set(catalogs) | (set(KNOWN_STACKS) & {s.get("stack_name") for s in stacks.values()})
        names |= {s.get("stack_name") for s in stacks.values() if str(s.get("stack_name", "")).startswith("pai-")}
        names |= {s.get("stack_name") for s in stacks.values()
                  if is_pai_gpu_profile((s.get("profile") or profiles.get(s.get("virtual_desktop_profile_id"))
                                         or {}).get("profile_name"))}
        if stack:
            names = {stack}
        rows, views = [], []
        for name in sorted(n for n in names if n):
            stack_id, item = find_named(stacks, "stack_name", name)
            doc = catalogs.get(name)
            view = stack_view(stack_id, item, profiles) if item else {"id": None, "name": name, "ami_id": None}
            current = (doc or {}).get("current") or {}
            view["catalog"] = {"current": current.get("ami_id"), "previous": ((doc or {}).get("previous") or {}).get("ami_id"),
                               "status": (doc or {}).get("status"), "pending": (doc or {}).get("pending")}
            view["in_sync"] = bool(item) and current.get("ami_id") == view["ami_id"]
            if doc and doc.get("pending"):
                inv.warn(f"{name}: a {doc['pending'].get('action')} did not finish; re-run it")
            if item and not item.get("project_ids"):
                inv.warn(f"{name} is not attached to any EDH project: users cannot see it")
            views.append(view)
            rows.append([name, view["id"] or "-", view["ami_id"] or "-", view["catalog"]["current"] or "-",
                         view["catalog"]["previous"] or "-", view.get("profile") or "-",
                         view.get("share_scope") or "-", ",".join(view.get("projects") or []) or "-",
                         "yes" if view["in_sync"] else "NO" if item else "retired" if (doc or {}).get("status") == "retired" else "-"])
        lines = table(["STACK", "ID", "AMI (EDH)", "CATALOG N", "CATALOG N-1", "PROFILE", "SHARE", "PROJECTS", "IN SYNC"],
                      rows) if rows else ["No PAI software stacks found."]
        return {"stacks": views, "catalog_prefix": CATALOG_PREFIX}, lines

    inv.execute(run)


@stack_group.command("scope")
@json_option
@click.pass_context
def scope_cmd(ctx, as_json):
    """Print the token scope these commands need (no network access)."""
    inv = AdminInvocation(ctx, "admin.stack.scope", as_json)
    text = json.dumps(ADMIN_STACK_SCOPE, indent=2)
    inv.execute(lambda: ({"scope": ADMIN_STACK_SCOPE}, [text]))
