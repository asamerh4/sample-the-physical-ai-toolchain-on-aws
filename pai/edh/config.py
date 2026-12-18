"""Settings for the optional EDH integration (``pai edh ...``).

Settings come from the ``edh`` block of the repository's ``config.json``, from environment variables, from
what the last ``pai edh login`` on this machine remembered and, on a PAI desktop, from the system layer. An
explicit ``cluster_id`` argument (for example from ``--cluster-id``) wins over the environment, the environment
wins over ``config.json``, ``config.json`` wins over the remembered login (cluster id, portal URL, user name and
certificate pin, read from the owner-only state file ``pai.edh.credentials.remembered_login``), and the
remembered login wins over the system layer, so that after one login no command needs any configuration.

The system layer is ``/etc/pai/config.json`` (``SYSTEM_CONFIG_PATH``), which PAI's desktop setup writes on EDH
desktops (``edh-on-aws/desktop``, step owner): ``{"edh": {"clusterId", "endpoint", "tlsPinSha256" or
"caBundle" (an absolute path), "region"}}``. It is read only when the file and its folder are owned by root and
writable by nobody else, only these five keys count, and its endpoint, pin and CA bundle apply only to its own
cluster and portal. With it, ``pai edh login`` works on a desktop without any other configuration.

Keys may be written in camelCase (as below) or snake_case. Values stored with ``pai config set`` are strings;
numbers, lists, objects and windows are converted here.

``config.json`` is committed. In the upstream repository the ``edh`` block holds design defaults only and every
environment value is an empty string, which counts as "not set". A team writes its own values once with
``pai edh init`` (``TEAM_KEYS`` below: the cluster, portal, Region, certificate trust and the network EDH
reports, never a token, a password, a user name or an AWS profile) and may commit them to its own fork, never to
a public repository. Personal values (user name, AWS profile) belong in the environment or in what
``pai edh login`` remembers.

Example ``edh`` block (every key is optional; the ``//`` notes explain the keys and are not part of the file)::

    "edh": {
      "clusterId": "edh-example",                  // EDH cluster id; or PAI_EDH_CLUSTER
      "endpoint": "https://edh.example.com",       // EDH portal base URL, https only; or PAI_EDH_ENDPOINT
      "user": "jdoe",                              // EDH user name; or PAI_EDH_USER (`pai edh login` remembers it)
      "caBundle": "~/certs/edh-ca.pem",            // PEM with the CA that signed the portal certificate; a
                                                   //   relative path is relative to the folder of config.json
      "tlsPinSha256": "<64 hex characters>",       // SHA-256 of the portal certificate (DER); print it with
                                                   //   `pai edh admin tls-pin --from-acm <certificate ARN>`
      "tlsCertAcmArn": "",                         // the ACM certificate the pin was read from (informational)
      "region": "<region>",                        // AWS Region of EDH and of the token secret; else
                                                   //   AWS_DEFAULT_REGION, aws.region or the AWS profile's Region
      "version": "26.11.0",                        // EDH release that `pai edh init` found (informational)
      "vpcId": "vpc-example",                      // EDH's VPC, found by `pai edh init` (informational)
      "desktopSubnets": [                          // EDH's private subnets with their Availability Zones, found
        {"id": "subnet-example1", "az": "<az>", "azId": "<az-id>"}   //   by `pai edh init`; compare zones by
      ],                                           //   AZ ID, because AZ names differ per account
      "awsProfile": "",                            // optional AWS profile for Secrets Manager and pricing reads
      "tokenSecretId": "",                         // default: physical-ai/edh/<clusterId>/<user>
      "tokenSecretKmsKeyId": "",                   // KMS key for a new token secret; default: AWS managed key
      "availabilityDefault": "workday",            // workday | on-demand | reserved
      "workdayWindow": "08:00-19:00",              // Monday to Friday window in scheduleTimezone
      "scheduleTimezone": "UTC",                   // EDH's schedule time zone (UTC unless EDH's setup changed it)
      "softwareStackId": "",                       // EDH software stack id or name for new desktops; empty:
                                                   //   the one stack you may use for the instance type, else
                                                   //   the one PAI GPU stack, else EDH's default Ubuntu 24.04
                                                   //   x86_64 stack
      "instanceType": "g6e.4xlarge",               // default desktop type; must be in the stack's profile
      "fallbackInstanceTypes": ["g6e.8xlarge"],    // ordered capacity fallback, each in the same profile
      "project": "",                               // EDH project used for desktops
      "reserved": {                                // optional targeted capacity reservation ("reserved" option)
        "capacityReservationId": "cr-example",
        "subnetId": "subnet-example",              // private subnet in the reservation's Availability Zone
        "instanceType": "g6e.4xlarge",             // must be in the stack's profile
        "endsAt": "2027-06-30T18:00:00Z"           // the CLI warns before the reservation ends
      },
      "batch": {},                                 // Batch front door: defaultQueue, namePrefix (default pai-),
                                                   //   logGroup; `pai edh init --refresh` writes them
      "runs": {},                                  // run records and outputs: recordsBucket, outputsBucket,
                                                   //   modelsBucket (`runs keep`), outputsExpireDays (14),
                                                   //   localDir (~/pai-runs); `pai edh init --refresh` writes them
      "eks": {},                                   // EKS front doors: written by `pai edh init --refresh` from
                                                   //   /<project>/edh/eks/* (clusters, profiles, pools)
      "catalog": {},                               // job catalog: lock (relative to the folder of config.json),
                                                   //   overlays, required, skipped, project (the PAI project
                                                   //   name, default physical-ai)
      "desktopInstallDiskGb": 200,                 // root volume of `desktop create --install` without --disk
      "desktopSoftwareParameter": "",              // default /physical-ai/edh/desktop-software: the settings
                                                   //   parameter of PAI's desktop software documents; set
                                                   //   /<project_name>/edh/desktop-software for another project
      "imageBakeProject": "",                      // EDH project of `pai edh image bake` builders; default: the
                                                   //   project the PAI image documents accept, else pai-image-bake
      "clusters": {"edh-other": {"endpoint": "https://edh-other.example.com"}}   // per-cluster overrides
    }

Environment overrides: ``PAI_EDH_CLUSTER``, ``PAI_EDH_ENDPOINT``, ``PAI_EDH_USER``, ``PAI_EDH_CA_BUNDLE`` and
``PAI_EDH_TLS_PIN_SHA256``. ``PAI_EDH_TOKEN`` (with ``PAI_EDH_USER``) supplies a token for CI; see
``pai.edh.credentials``. No setting or variable disables TLS verification.

Writing: ``updated_config`` applies the team keys to a loaded ``config.json`` (keeping every other key, the
key order and each key's spelling, and updating an ``edh.clusters.<cluster_id>`` override of the same setting
so that ``load_settings`` resolves the new value), ``text_diff`` and ``edh_block_diff`` show the change, and
``write_config`` replaces the file atomically (temporary file in the same directory, then rename).
``render_config`` keeps the committed layout (two-space indent, short lists of values on one line), so a
rewrite changes only the lines of the keys that changed.
"""

from __future__ import annotations

import copy
import difflib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

CLUSTER_ID_RE = re.compile(r"^edh-[A-Za-z0-9]{1,32}$")
# EDH's own user-name rule (USER_REGEX_PATTERN in the EDH web interface configuration).
USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
SUBNET_ID_RE = re.compile(r"^subnet-[0-9a-f]{8,17}$")
VPC_ID_RE = re.compile(r"^vpc-[0-9a-f]{8,17}$")
# A KMS key for the token secret: a key id, a multi-Region key id, an alias, or the ARN of a key or an alias.
KMS_KEY_RE = re.compile(r"^(?:arn:aws[a-z-]*:kms:[a-z0-9-]+:\d{12}:(?:key/[A-Za-z0-9-]+|alias/[A-Za-z0-9/_-]+)"
                        r"|alias/[A-Za-z0-9/_-]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                        r"|mrk-[0-9a-f]{32})$")
SECRET_ID_PREFIX = "physical-ai/edh"
# The keys `pai edh init` writes: the team's non-secret EDH settings. Never a token, a password, a user name or
# an AWS profile; the user name and the profile are personal (environment, or what `pai edh login` remembers).
# The order is the committed block's: a key that is new to a block goes right after the nearest earlier one.
# `pai edh init --refresh` also writes the blocks of the PAI deployment (catalog spec 12.7): batch, runs, eks and
# catalog. The upstream config.json keeps them empty.
TEAM_KEYS = ("clusterId", "endpoint", "caBundle", "tlsPinSha256", "tlsCertAcmArn", "region", "version", "vpcId",
             "desktopSubnets", "project", "availabilityDefault", "batch", "runs", "eks", "catalog")
DEFAULT_WORKDAY_WINDOW = (480, 1140)
# The EDH software stack of the PAI desktop image (`pai edh admin stack register` creates it): the default
# --stack of `register` and `rollover`. `desktop create` does not prefer it by name: without edh.softwareStackId it
# takes the one PAI GPU stack that fits, else EDH's default Ubuntu 24.04 x86_64 stack.
DEFAULT_SOFTWARE_STACK = "pai-isaacsim6"
# No built-in Region: the solution is environment-agnostic. When neither edh.region, AWS_DEFAULT_REGION nor
# aws.region is set, ``EdhSettings.region`` is None and boto3 uses the AWS profile's own Region; commands that
# need a Region and find none stop with a hint instead of guessing.
DEFAULT_REGION = None

ENV_CLUSTER = "PAI_EDH_CLUSTER"
ENV_ENDPOINT = "PAI_EDH_ENDPOINT"
ENV_USER = "PAI_EDH_USER"
ENV_CA_BUNDLE = "PAI_EDH_CA_BUNDLE"
ENV_TLS_PIN = "PAI_EDH_TLS_PIN_SHA256"

# The system settings layer that PAI's desktop setup writes (lowest precedence, below the remembered login).
SYSTEM_CONFIG_PATH = "/etc/pai/config.json"
SYSTEM_OWNER_UID = 0          # the file and its folder must belong to root
SYSTEM_MAX_BYTES = 64 * 1024
# The settings parameter of PAI's desktop software documents (edh-on-aws/infra, desktop_software.tf).
DEFAULT_DESKTOP_SOFTWARE_PARAMETER = "/physical-ai/edh/desktop-software"
SSM_PARAMETER_RE = re.compile(r"^/[A-Za-z0-9_.-]{1,64}(?:/[A-Za-z0-9_.-]{1,64}){1,8}$")
DEFAULT_INSTALL_DISK_GB = 200
EDH_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class EdhConfigError(ValueError):
    """Invalid or inconsistent EDH settings (exit code 2, usage)."""


class ConfigChangedError(EdhConfigError):
    """``config.json`` changed between reading and writing it; nothing was written."""


@dataclass
class EdhSettings:
    """Resolved EDH settings. Contains no secrets."""

    cluster_id: str | None
    endpoint: str | None
    user: str | None
    ca_bundle: str | None = None
    tls_pin_sha256: str | None = None
    region: str | None = None
    aws_profile: str | None = None
    token_secret_id: str | None = None
    token_secret_kms_key_id: str | None = None  # edh.tokenSecretKmsKeyId: KMS key of a new token secret
    availability_default: str = "workday"
    workday_window: tuple = DEFAULT_WORKDAY_WINDOW
    schedule_timezone: str = "UTC"
    software_stack_id: Any = None
    instance_type: str | None = None
    fallback_instance_types: tuple = field(default_factory=tuple)
    project: str | None = None
    reserved: dict | None = None  # {capacity_reservation_id, subnet_id, instance_type, ends_at}
    batch: dict | None = None
    # The PAI deployment's team blocks (`pai edh init --refresh`): read by pai edh run, runs, pipeline and eks.
    runs: dict | None = None     # edh.runs: recordsBucket, outputsBucket, modelsBucket, outputsExpireDays, localDir
    eks: dict | None = None      # edh.eks: the team's EKS front doors (see pai.edh.eks_backend)
    catalog: dict | None = None  # edh.catalog: lock, overlays, required, skipped, project
    # PAI desktop software (pai edh desktop install, desktop create --install) and image bakes.
    desktop_install_disk_gb: int = DEFAULT_INSTALL_DISK_GB      # edh.desktopInstallDiskGb
    desktop_software_parameter: str | None = None               # edh.desktopSoftwareParameter
    image_bake_project: str | None = None                       # edh.imageBakeProject
    # Written by `pai edh init` from EDH's own record (informational; commands re-read EDH where it matters).
    tls_cert_acm_arn: str | None = None  # the ACM certificate the pin was read from
    edh_version: str | None = None       # edh.version: the EDH release found by `pai edh init`
    vpc_id: str | None = None            # EDH's VPC
    desktop_subnets: tuple = field(default_factory=tuple)  # ({"id", "az", "az_id"}, ...) EDH's private subnets

    @property
    def secret_id(self) -> str | None:
        """Secrets Manager id of this user's token: ``physical-ai/edh/<cluster_id>/<user>``."""
        if self.token_secret_id:
            return self.token_secret_id
        if self.cluster_id and self.user:
            return f"{SECRET_ID_PREFIX}/{self.cluster_id}/{self.user}"
        return None

    @property
    def host(self) -> str | None:
        return urlsplit(self.endpoint).hostname if self.endpoint else None


def _snake(key: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", key).lower()


def _normalize(block: Any) -> dict:
    if not isinstance(block, Mapping):
        return {}
    return {_snake(str(k)): v for k, v in block.items() if not str(k).startswith("_")}


def _text(value: Any) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _minutes(hhmm: str) -> int:
    hhmm = hhmm.strip()
    if ":" in hhmm:
        hours, minutes = hhmm.split(":", 1)
        value = int(hours) * 60 + int(minutes)
        if not (0 <= int(minutes) < 60):
            raise ValueError(hhmm)
    else:
        value = int(hhmm)
    if not 0 <= value <= 1440:
        raise ValueError(hhmm)
    return value


def parse_window(value: Any, default: tuple = DEFAULT_WORKDAY_WINDOW) -> tuple:
    """Parse a daily window into EDH minutes: ``(480, 1140)``, ``"08:00-19:00"``, ``"480-1140"``."""
    if value is None or value == "" or value == ():
        return tuple(default)
    try:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            start, stop = (_minutes(str(v)) for v in value)
        else:
            parts = re.split(r"\s*[-,]\s*", str(value).strip())
            if len(parts) != 2:
                raise ValueError(value)
            start, stop = (_minutes(p) for p in parts)
    except (TypeError, ValueError):
        raise EdhConfigError(
            f"invalid window {value!r}: use HH:MM-HH:MM in the cluster time zone, for example 08:00-19:00"
        ) from None
    if not start < stop:
        raise EdhConfigError(
            f"invalid window {value!r}: the start must be before the stop; EDH cannot run windows across midnight"
        )
    return (start, stop)


def _types(value: Any) -> tuple:
    if value is None or value == "":
        return ()
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return tuple(t for t in (str(i).strip() for i in items) if t)


def _sub_block(value: Any) -> dict | None:
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else None
        except ValueError:
            raise EdhConfigError(f"expected a JSON object, got {value!r}") from None
    block = {k: (v.strip() if isinstance(v, str) else v) for k, v in _normalize(value).items()}
    block = {k: v for k, v in block.items() if v not in (None, "")}
    return block or None


def _kms_key(value: Any) -> str | None:
    value = _text(value)
    if value is not None and not KMS_KEY_RE.match(value):
        raise EdhConfigError(f"edh.tokenSecretKmsKeyId {value!r} is not a KMS key id, alias or ARN")
    return value


def _disk_gb(value: Any) -> int:
    text = _text(value)
    if text is None:
        return DEFAULT_INSTALL_DISK_GB
    try:
        size = int(text)
    except ValueError:
        raise EdhConfigError(f"edh.desktopInstallDiskGb {value!r} is not a whole number of GiB") from None
    if not 1 <= size <= 16384:
        raise EdhConfigError(f"edh.desktopInstallDiskGb {size} is outside 1..16384 GiB")
    return size


def _parameter_name(value: Any) -> str | None:
    value = _text(value)
    if value is not None and not SSM_PARAMETER_RE.match(value):
        raise EdhConfigError(f"edh.desktopSoftwareParameter {value!r} is not an SSM parameter name such as "
                             "/<project_name>/edh/desktop-software")
    return value


def _edh_project(value: Any, key: str) -> str | None:
    value = _text(value)
    if value is not None and not EDH_PROJECT_RE.match(value):
        raise EdhConfigError(f"edh.{key} {value!r}: use letters, digits, '.', '_' and '-'")
    return value


def _stack_id(value: Any) -> Any:
    value = _text(value)
    return int(value) if value is not None and value.isdigit() else value


def parse_subnets(value: Any) -> tuple:
    """``edh.desktopSubnets`` as ``({"id", "az", "az_id"}, ...)``.

    Accepts the list ``pai edh init`` writes (``[{"id", "az", "azId"}]``), a JSON string of it (``pai config
    set``), plain subnet ids, or a map ``{subnet id: {"az", "azId"}}``. AZ name and AZ ID may be missing.
    """
    if value is None or value == "" or value == () or value == []:
        return ()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [v for v in (p.strip() for p in value.split(",")) if v]
    if isinstance(value, Mapping):
        value = [dict(_normalize(v) if isinstance(v, Mapping) else {}, id=k) for k, v in value.items()]
    if not isinstance(value, (list, tuple)):
        raise EdhConfigError("edh.desktopSubnets must be a list of {\"id\", \"az\", \"azId\"} objects")
    subnets = []
    for item in value:
        entry = {"id": item} if isinstance(item, str) else (_normalize(item) if isinstance(item, Mapping) else {})
        subnet_id = _text(entry.get("id") or entry.get("subnet_id"))
        if not subnet_id or not SUBNET_ID_RE.match(subnet_id):
            raise EdhConfigError(f"invalid subnet in edh.desktopSubnets: {item!r} (expected subnet-<hex>)")
        subnets.append({"id": subnet_id, "az": _text(entry.get("az")), "az_id": _text(entry.get("az_id"))})
    return tuple(subnets)


def subnet_for_zone(settings: Any, zone: str | None) -> str | None:
    """The EDH desktop subnet (``edh.desktopSubnets``) in an Availability Zone, by AZ ID or AZ name, or None.

    Reserved desktops need a subnet in the reservation's zone. An AZ ID (``euw1-az1``) is the same zone in every
    account; an AZ name (``eu-west-1a``) is matched only within the account that ``pai edh init`` read it in.
    None when no subnet or more than one subnet matches.
    """
    zone = _text(zone)
    if not zone:
        return None
    zone = zone.lower()
    subnets = getattr(settings, "desktop_subnets", None) or ()
    matches = [s["id"] for s in subnets if zone in (str(s.get("az_id") or "").lower(), str(s.get("az") or "").lower())]
    return matches[0] if len(matches) == 1 else None


def validate_endpoint(endpoint: str) -> str:
    """Return the normalized base URL or raise EdhConfigError. Only ``https://host[:port]`` is accepted."""
    parts = urlsplit(endpoint.strip())
    if parts.scheme != "https":
        raise EdhConfigError(f"the EDH endpoint must start with https:// (got {endpoint!r})")
    if not parts.hostname or parts.username or parts.password:
        raise EdhConfigError("the EDH endpoint must be https://host[:port] without user information")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise EdhConfigError(
            "the EDH endpoint must be the portal base URL (https://host[:port]) without a path or query"
        )
    try:
        parts.port
    except ValueError:
        raise EdhConfigError(f"invalid port in the EDH endpoint {endpoint!r}") from None
    return f"https://{parts.netloc}"


def _read_config() -> dict:
    try:
        from pai import config as pai_config  # walks up to the repository's config.json
    except FileNotFoundError:
        return {}
    try:
        return pai_config.load()
    except (FileNotFoundError, ValueError):
        return {}


def _remembered(cluster_id: str | None, env: Mapping) -> dict:
    from pai.edh.credentials import remembered_login  # lazy: credentials imports this module

    try:
        return remembered_login(cluster_id, env)
    except Exception:  # noqa: BLE001 - an unreadable state directory only means nothing is remembered
        return {}


def _system_file_ok(info: os.stat_result, kind) -> bool:
    return kind(info.st_mode) and info.st_uid == SYSTEM_OWNER_UID and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def system_settings(path: str | None = None) -> dict:
    """The system layer (``/etc/pai/config.json``): ``{"cluster_id", "endpoint", "tls_pin_sha256", "ca_bundle",
    "region"}`` with only the keys it sets, or ``{}``.

    Read only on POSIX systems, only when the file is a regular file and its folder a directory, both owned by root
    (``SYSTEM_OWNER_UID``) and writable by nobody else, and never through a symbolic link. Only the ``edh`` keys
    ``clusterId``, ``endpoint``, ``tlsPinSha256``, ``caBundle`` (an absolute path) and ``region`` count; an invalid
    value drops the whole layer, because a wrong portal must never be used silently.
    """
    path = SYSTEM_CONFIG_PATH if path is None else path
    if os.name != "posix" or not path:
        return {}
    try:
        folder = os.lstat(os.path.dirname(path) or "/")
        if not _system_file_ok(folder, stat.S_ISDIR):
            return {}
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return {}
    try:
        info = os.fstat(fd)
        if not _system_file_ok(info, stat.S_ISREG) or info.st_size > SYSTEM_MAX_BYTES:
            return {}
        with os.fdopen(fd, "rb") as handle:
            fd = None
            data = json.loads(handle.read(SYSTEM_MAX_BYTES + 1).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    finally:
        if fd is not None:
            os.close(fd)
    block = _normalize(data.get("edh") if isinstance(data, Mapping) else None)
    found = {key: _text(block.get(key)) for key in ("cluster_id", "endpoint", "tls_pin_sha256", "ca_bundle", "region")}
    found = {key: value for key, value in found.items() if value}
    try:
        if not found.get("cluster_id") or not CLUSTER_ID_RE.match(found["cluster_id"]):
            return {}
        if found.get("endpoint"):
            found["endpoint"] = validate_endpoint(found["endpoint"])
        if found.get("ca_bundle") and not os.path.isabs(found["ca_bundle"]):
            return {}
        if found.get("tls_pin_sha256"):
            from pai.edh import tls

            found["tls_pin_sha256"] = tls.normalize_pin(found["tls_pin_sha256"])
    except (EdhConfigError, ValueError):
        return {}
    return found


def apply_system_layer(settings: "EdhSettings", system: Mapping | None = None) -> "EdhSettings":
    """``settings`` with the unset values filled from the system layer (``system_settings()`` by default).

    The layer applies only to its own cluster: nothing is taken when the settings name another cluster id. Its
    portal is taken only when no portal is set, and its certificate trust (pin or CA bundle) only when no trust is
    set and the portal is the system layer's own.
    """
    from dataclasses import replace

    system = system_settings() if system is None else system
    if not system or (settings.cluster_id and settings.cluster_id != system.get("cluster_id")):
        return settings
    changes: dict = {}
    if not settings.cluster_id:
        changes["cluster_id"] = system["cluster_id"]
    endpoint = settings.endpoint
    if not endpoint and system.get("endpoint"):
        endpoint = changes["endpoint"] = system["endpoint"]
    same_portal = bool(endpoint and system.get("endpoint")
                       and urlsplit(endpoint).hostname == urlsplit(system["endpoint"]).hostname)
    if same_portal and not settings.tls_pin_sha256 and not settings.ca_bundle:
        if system.get("tls_pin_sha256"):
            changes["tls_pin_sha256"] = system["tls_pin_sha256"]
        elif system.get("ca_bundle"):
            changes["ca_bundle"] = system["ca_bundle"]
    if not settings.region and system.get("region"):
        changes["region"] = system["region"]
    return replace(settings, **changes) if changes else settings


def resolve_ca_bundle(value: Any, config_dir: Path | str | None) -> str | None:
    """``edh.caBundle`` as a usable path: ``~`` expanded; a relative path is relative to the folder of config.json
    (``pai edh init`` stores a CA file inside the checkout that way, so the committed value works on every
    computer)."""
    value = _text(value)
    if value is None:
        return None
    expanded = os.path.expanduser(value)
    if os.path.isabs(expanded) or config_dir is None:
        return expanded
    return os.path.normpath(os.path.join(str(config_dir), expanded))


def load_settings(cluster_id: str | None = None, *, config: Mapping | None = None,
                  environ: Mapping | None = None, remembered: bool = True,
                  config_dir: Path | str | None = None) -> EdhSettings:
    """Resolve EDH settings: argument > environment > ``config.json`` (``edh`` block, then ``edh.clusters``)
    > the last ``pai edh login`` on this machine (``remembered``; cluster id, endpoint, user and pin only).

    ``config`` and ``environ`` replace ``config.json`` and ``os.environ`` (tests, tools); ``config_dir`` is the
    folder that a relative ``edh.caBundle`` of ``config`` is relative to (the folder of the repository's
    config.json when ``config`` is not given). ``pai edh login`` passes ``remembered=False`` and applies what it
    remembered itself, after its own options.
    """
    env = os.environ if environ is None else environ
    if config is None and config_dir is None:
        path = config_path()
        config_dir = path.parent if path is not None else None
    full = dict(_read_config() if config is None else config)
    block = _normalize(full.get("edh"))
    clusters = block.pop("clusters", None)

    cid = _text(cluster_id) or _text(env.get(ENV_CLUSTER)) or _text(block.get("cluster_id"))
    memory = _remembered(cid, env) if remembered and (cid is None or CLUSTER_ID_RE.match(cid)) else {}
    cid = cid or memory.get("cluster_id")
    if cid and isinstance(clusters, Mapping) and isinstance(clusters.get(cid), Mapping):
        block.update(_normalize(clusters[cid]))

    endpoint = _text(env.get(ENV_ENDPOINT)) or _text(block.get("endpoint")) or memory.get("endpoint")
    user = _text(env.get(ENV_USER)) or _text(block.get("user")) or memory.get("user")
    region = (_text(block.get("region")) or _text(env.get("AWS_DEFAULT_REGION"))
              or _text((full.get("aws") or {}).get("region") if isinstance(full.get("aws"), Mapping) else None)
              or DEFAULT_REGION)

    if cid and not CLUSTER_ID_RE.match(cid):
        raise EdhConfigError(f"invalid EDH cluster id {cid!r}: expected edh- followed by letters and digits")
    if user and not USER_RE.match(user):
        raise EdhConfigError(f"invalid EDH user name {user!r}")
    if endpoint:
        endpoint = validate_endpoint(endpoint)
    ca_bundle = _text(env.get(ENV_CA_BUNDLE)) or resolve_ca_bundle(block.get("ca_bundle"), config_dir)
    pin = _text(env.get(ENV_TLS_PIN)) or _text(block.get("tls_pin_sha256"))
    if not pin and not ca_bundle and memory.get("tls_cert_sha256") and memory.get("endpoint") and endpoint \
            and urlsplit(memory["endpoint"]).hostname == urlsplit(endpoint).hostname:
        pin = memory["tls_cert_sha256"]  # a remembered pin belongs to the portal it was remembered for only

    from pai.edh import availability  # local import: availability imports this module

    settings = EdhSettings(
        cluster_id=cid,
        endpoint=endpoint,
        user=user,
        ca_bundle=ca_bundle,
        tls_pin_sha256=pin,
        region=region,
        aws_profile=_text(block.get("aws_profile")),
        token_secret_id=_text(block.get("token_secret_id")),
        token_secret_kms_key_id=_kms_key(block.get("token_secret_kms_key_id")),
        availability_default=availability.normalize_option(_text(block.get("availability_default")) or "workday"),
        workday_window=parse_window(block.get("workday_window")),
        schedule_timezone=_text(block.get("schedule_timezone")) or "UTC",
        software_stack_id=_stack_id(block.get("software_stack_id")),
        instance_type=_text(block.get("instance_type")),
        fallback_instance_types=_types(block.get("fallback_instance_types")),
        project=_text(block.get("project")),
        reserved=_sub_block(block.get("reserved")),
        batch=_sub_block(block.get("batch")),
        runs=_sub_block(block.get("runs")),
        eks=_sub_block(block.get("eks")),
        catalog=_sub_block(block.get("catalog")),
        desktop_install_disk_gb=_disk_gb(block.get("desktop_install_disk_gb")),
        desktop_software_parameter=_parameter_name(block.get("desktop_software_parameter")),
        image_bake_project=_edh_project(block.get("image_bake_project"), "imageBakeProject"),
        tls_cert_acm_arn=_text(block.get("tls_cert_acm_arn")),
        edh_version=_text(block.get("version")),
        vpc_id=_text(block.get("vpc_id")),
        desktop_subnets=parse_subnets(block.get("desktop_subnets")),
    )
    if settings.tls_pin_sha256:
        from pai.edh import tls

        settings.tls_pin_sha256 = tls.normalize_pin(settings.tls_pin_sha256)
    if remembered and config is None:
        # The system layer belongs to the files a command reads; a caller that passes its own configuration (tests,
        # tools) replaces it too. `pai edh login` (remembered=False) applies it after the remembered login.
        settings = apply_system_layer(settings)
    return settings


# ---------------------------------------------------------------------------------------------------------
# Writing the team keys (`pai edh init`)
# ---------------------------------------------------------------------------------------------------------

_ABSENT = object()


def config_path() -> Path | None:
    """The repository's ``config.json`` (the one ``load_settings`` reads), or None outside a checkout."""
    try:
        from pai import config as pai_config  # walks up to the repository's config.json
    except FileNotFoundError:
        return None
    return Path(pai_config.CONFIG_PATH)


def read_config_file(path: Path | str) -> tuple:
    """``(text, data)`` of a configuration file. Raises EdhConfigError when it is not a JSON object."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise EdhConfigError(f"{Path(path).name} is not valid JSON ({exc})") from None
    if not isinstance(data, dict):
        raise EdhConfigError(f"{Path(path).name} must hold a JSON object")
    return text, data


def key_spellings(block: Mapping, key: str) -> list:
    """The existing spellings of a setting in a block (``clusterId`` or ``cluster_id``)."""
    wanted = _snake(key)
    return [k for k in block if isinstance(k, str) and not k.startswith("_") and _snake(k) == wanted]


def _unset(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {} or value == ()


def check_team_values(updates: Mapping) -> None:
    """Refuse anything but the team keys, and any value that looks like a secret (a token, a password)."""
    from pai.edh.credentials import redact  # lazy: credentials imports this module

    for key, value in updates.items():
        if key not in TEAM_KEYS:
            raise EdhConfigError(f"edh.{key} is not a team setting; `pai edh init` writes only {', '.join(TEAM_KEYS)}")
        try:
            text = json.dumps(value, sort_keys=True)
        except (TypeError, ValueError):
            raise EdhConfigError(f"edh.{key} must be a JSON value") from None
        if redact(text) != text:
            raise EdhConfigError(f"refusing to write edh.{key}: the value looks like a token or a password")


def _add(block: dict, name: str, value: Any) -> None:
    """Add a key that ``block`` lacks, right after the nearest earlier team key it holds (else at the end)."""
    anchor = None
    if name in TEAM_KEYS:
        for earlier in reversed(TEAM_KEYS[:TEAM_KEYS.index(name)]):
            spellings = key_spellings(block, earlier)
            if spellings:
                anchor = spellings[-1]
                break
    items = list(block.items())
    position = next((i + 1 for i, (k, _) in enumerate(items) if k == anchor), len(items))
    items.insert(position, (name, value))
    block.clear()
    block.update(items)


def updated_config(full: Mapping, updates: Mapping, *, cluster_id: str | None = None) -> tuple:
    """``(new configuration, changes)`` with the team keys in ``updates`` applied to the ``edh`` block.

    ``updates`` uses the camelCase names of ``TEAM_KEYS``. Every other key keeps its value, its place and its
    spelling; a setting already written in snake_case is updated under that name, and a new key goes next to
    the team key before it (``TEAM_KEYS`` order). An unset value (``""``, ``[]``) is not added for a key that
    is absent, and clears a key that is present. An override of the same setting in
    ``edh.clusters.<cluster_id>`` is updated too, because it wins in ``load_settings``. ``changes`` lists
    ``(dotted key, old value, new value)``; ``old`` is None for an added key. ``full`` is not modified.
    """
    check_team_values(updates)
    new = copy.deepcopy(dict(full))
    block = new.get("edh")
    if not isinstance(block, dict):
        block = {}
        new["edh"] = block
    changes = []
    for key, value in updates.items():
        for name in key_spellings(block, key) or [key]:
            old = block.get(name, _ABSENT)
            if (old is _ABSENT and _unset(value)) or old == value:
                continue
            if old is _ABSENT:
                _add(block, name, copy.deepcopy(value))
            else:
                block[name] = copy.deepcopy(value)
            changes.append((f"edh.{name}", None if old is _ABSENT else old, value))
    clusters = block.get("clusters")
    override = clusters.get(cluster_id) if cluster_id and isinstance(clusters, dict) else None
    if isinstance(override, dict):
        for key, value in updates.items():
            for name in key_spellings(override, key):
                if override[name] != value:
                    changes.append((f"edh.clusters.{cluster_id}.{name}", override[name], value))
                    override[name] = copy.deepcopy(value)
    return new, changes


_INDENT = "  "
_INLINE_WIDTH = 100  # a list of values, or a flat object inside a list, up to this length stays on one line


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _render(value: Any, level: int) -> str:
    pad, inner = _INDENT * level, _INDENT * (level + 1)
    if isinstance(value, Mapping):
        if not value:
            return "{}"
        items = [f"{inner}{json.dumps(str(key))}: {_render(item, level + 1)}" for key, item in value.items()]
        return "{\n" + ",\n".join(items) + "\n" + pad + "}"
    if isinstance(value, (list, tuple)):
        if not value:
            return "[]"
        if all(_scalar(item) for item in value):
            text = json.dumps(list(value))
            if len(text) <= _INLINE_WIDTH:
                return text
        items = []
        for item in value:
            text = json.dumps(dict(item)) if isinstance(item, Mapping) and item and all(
                _scalar(v) for v in item.values()) else None
            items.append(inner + (text if text and len(text) <= _INLINE_WIDTH else _render(item, level + 1)))
        return "[\n" + ",\n".join(items) + "\n" + pad + "]"
    return json.dumps(value)


def render_config(data: Mapping) -> str:
    """The file text: two-space indent like ``pai config set``, short lists of values on one line and flat
    objects in a list one per line (as in the committed ``config.json``), and a final newline."""
    return _render(data, 0) + "\n"


def _block_lines(full: Mapping | None) -> list:
    block = (full or {}).get("edh") if isinstance(full, Mapping) else None
    return _render({"edh": block if isinstance(block, Mapping) else {}}, 0).splitlines()


def edh_block_diff(old: Mapping | None, new: Mapping | None, name: str = "config.json") -> list:
    """Unified diff (lines) of the ``edh`` blocks of two configurations; empty when they are equal."""
    return list(difflib.unified_diff(_block_lines(old), _block_lines(new), f"{name} (before)", f"{name} (after)",
                                     n=1, lineterm=""))


def text_diff(old_text: str | None, new_text: str, name: str = "config.json") -> list:
    """Unified diff (lines) of two file texts; empty when they are equal."""
    return list(difflib.unified_diff((old_text or "").splitlines(), new_text.splitlines(), f"{name} (before)",
                                     f"{name} (after)", n=1, lineterm=""))


def write_config(path: Path | str, data: Mapping, *, expected_text: str | None = None) -> Path:
    """Replace a configuration file atomically and return its path.

    The new text goes to a temporary file in the same directory, which is flushed to disk and renamed over the
    target (a symbolic link is followed, and the file keeps its permissions). With ``expected_text``, the file
    must still hold exactly that text (what the caller read), else ConfigChangedError and nothing is written.
    """
    target = Path(os.path.realpath(path))
    if expected_text is not None:
        try:
            current = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            current = None
        if current != expected_text:
            raise ConfigChangedError(f"{target.name} changed while it was being updated; nothing was written")
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(render_config(data))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    try:  # make the rename itself durable (POSIX); not available everywhere
        directory = os.open(str(target.parent), os.O_RDONLY)
    except OSError:
        return target
    try:
        os.fsync(directory)
    except OSError:
        pass
    finally:
        os.close(directory)
    return target
