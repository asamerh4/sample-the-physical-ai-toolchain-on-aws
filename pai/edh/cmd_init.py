"""`pai edh init`: write the team's non-secret EDH settings once (the ``edh`` block of ``config.json``).

Run it once per team: during the one-time setup by whoever installs EDH and PAI, or by the first engineer of the
team. Run it again after an EDH upgrade (a new cluster id) or a new portal certificate. It replaces hand-editing,
and nothing in it is specific to one cluster or account::

    pai edh init --cluster-id <cluster_id>                                         # publicly trusted certificate
    pai edh init --cluster-id <cluster_id> --tls-pin-from-acm <certificate-arn>    # EDH's default certificate
    pai edh init --cluster-id <cluster_id> --tls-pin-sha256 <sha256>               # the same pin, read out of band
    pai edh init --cluster-id <cluster_id> --ca-bundle <private-ca.pem>            # certificate from a private CA
    pai edh init --cluster-id <cluster_id> --endpoint https://<portal-host> --no-discover   # without AWS

Discovery (with AWS credentials; read-only)
    EDH's own record of the cluster is read with the caller's AWS credentials (SigV4: the default chain or
    ``--profile``): ``ssm:GetParameters`` (never decrypting) for the keys of ``/edh/<cluster_id>/configuration/``
    that init uses (``DISCOVERED_KEYS``) and for ``/edh/<cluster_id>/cdk_completed``, then ``ec2:DescribeSubnets``
    for EDH's private subnets. That is the permission ``pai edh doctor --aws`` needs as well: ``ssm:GetParameters``
    on ``parameter/edh/<cluster_id>/*`` and ``ec2:DescribeSubnets``. From it come the Region (which must be the
    Region the AWS session reads from: the CLI never guesses one), the EDH release, the portal
    (``LoadBalancerDNSName``; ``ControllerWebUIUrl``, the controller's own listener, only when EDH records no load
    balancer name), the VPC, the private subnets with their AZ names and AZ IDs, the cluster's DCV instance allow
    and deny lists and EDH's role names. ``--endpoint`` replaces the discovered portal, but only with a host that
    EDH records, because ``pai edh login`` refuses any other. Nothing is written to AWS or EDH.

The PAI deployment (``--refresh``, with AWS credentials; read-only)
    ``--refresh`` also reads what the PAI administrator deployed for the team, from PAI-owned SSM parameters of
    the PAI project (``--pai-project``, default ``edh.catalog.project`` or ``physical-ai``): the training-job
    catalog's summary ``/<project>/edh/job-catalog`` (``ssm:GetParameter``) and the EKS front doors
    ``/<project>/edh/eks/<cluster>`` (``ssm:GetParametersByPath``, only those that serve this EDH cluster). It
    writes the team blocks ``edh.batch`` (``namePrefix``, ``logGroup``, ``defaultQueue``), ``edh.runs``
    (``recordsBucket``, ``outputsBucket``, ``modelsBucket``), ``edh.catalog`` (``skipped``: why the deployment
    skipped an entry) and ``edh.eks`` (clusters, namespace, pools, limits and profiles; no role ARN). Keys the
    team set by hand (``runs.localDir``, ``runs.outputsExpireDays``, ``catalog.lock``, ``catalog.overlays``,
    ``catalog.required``) stay. Run it again after the PAI administrator changes the deployment.

Without AWS credentials, or with ``--no-discover``
    ``--endpoint`` is required and nothing is discovered; ``pai edh doctor --aws`` checks the rest later.

Certificate
    init connects to the portal and sends one anonymous ``GET /ping`` (no token, no password) on a connection
    that ``pai.edh.tls`` verified first. Without a certificate option the system trust store must verify the
    portal: a publicly trusted certificate needs nothing. Otherwise init requires exactly one of
    ``--ca-bundle``, ``--tls-pin-from-acm`` or ``--tls-pin-sha256`` (read out of band) and verifies the portal
    with it before anything is written. It never trusts the certificate a connection shows it, never prints
    that certificate's fingerprint, and nothing turns verification off.

Output
    Only the team keys (``pai.edh.config.TEAM_KEYS``) change; every other key of ``config.json`` stays as it is.
    init prints the change as a diff and replaces the file atomically; ``--dry-run`` prints the diff and the
    resulting block and writes nothing. It never writes a token, a password, a user name or an AWS profile.
    The team may commit the block to its own fork, never to a public repository. Then init prints the next
    steps: ``pai edh doctor``, ``pai edh admin bundle render`` (the one-time setup) and ``pai edh login``.

Only click and the standard library are imported at module level; boto3 is used through
``pai.edh.credentials`` and ``pai.edh.tls`` when AWS is called.
"""

from __future__ import annotations

import ast
import json
import os
import re
import ssl
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import click

from pai.edh import config as cfg
from pai.edh.output import (
    EXIT_AUTH, EXIT_CONFLICT, EXIT_EDH_ERROR, EXIT_NAMES, EXIT_NOT_FOUND, EXIT_OK, EXIT_TRANSPORT, EXIT_USAGE,
)

COMMAND = "init"
TESTED_RELEASE = "26.11.x"
SUPPORTED_RELEASE_RE = re.compile(r"^26\.11\.")
PING_PATH = "/ping"            # EDH's anonymous liveness page: answers "Alive"
PING_MAX_BYTES = 64 * 1024
DEFAULT_TIMEOUT = 15.0
SSM_BATCH = 10                 # GetParameters takes at most 10 names per call
# The keys of /edh/<cluster_id>/configuration/ that init reads (EDH writes each as a String).
DISCOVERED_KEYS = ("ClusterId", "Region", "Version", "VpcId", "PrivateSubnets", "LoadBalancerDNSName",
                   "ControllerWebUIUrl", "DCVAllowedInstances", "DCVDeniedInstances", "ControllerIAMRole",
                   "VdiNodeIAMRole")
READY_KEY = "cdk_completed"    # /edh/<cluster_id>/cdk_completed: "true" once EDH's installation finished
REGION_RE = re.compile(r"^[a-z]{2,4}(?:-[a-z]+)+-\d{1,2}$")
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
AVAILABILITY_CHOICES = ("workday", "workday-hold", "on-demand")
# EDH's roles that the one-time setup attaches PAI policies to (no HPC compute nodes: PAI uses none).
ROLE_KEYS = (("controller", "ControllerIAMRole"), ("vdi_node", "VdiNodeIAMRole"))
_DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedAccess", "AuthFailure",
           "InvalidClientTokenId", "ExpiredToken", "ExpiredTokenException", "UnrecognizedClientException",
           "InvalidSignatureException", "SignatureDoesNotMatch"}
_AUTH_ERRORS = {"NoCredentialsError", "PartialCredentialsError", "UnauthorizedSSOTokenError", "SSOTokenLoadError",
                "TokenRetrievalError", "CredentialRetrievalError", "NoAuthTokenError"}
_REASON_RE = re.compile(r"failed: (.+?)(?:\.?\s+(?:The EDH portal certificate|The server certificate|If the)|$)", re.S)

OPTIONS_HINT = (
    "Choose one, read out of band and never from this connection: --tls-pin-from-acm <certificate-arn> (EDH's "
    "default certificate, read from AWS Certificate Manager), --tls-pin-sha256 <sha256> (the pin that "
    "`pai edh admin tls-pin --from-acm <arn>` prints), or --ca-bundle <file> (a private CA). A trusted "
    "certificate and DNS name on the portal remain the recommended setup. TLS verification cannot be turned off."
)
PIN_HINT = (
    "Read the current certificate's pin out of band (`pai edh admin tls-pin --from-acm <certificate-arn>`). If "
    "the portal now has a publicly trusted certificate, run init without a certificate option."
)


class InitError(Exception):
    """init cannot go on; nothing was written. ``code`` is the exit code."""

    def __init__(self, code: int, message: str, hint: str | None = None):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


@dataclass
class _Run:
    json: bool
    warnings: list = field(default_factory=list)

    def warn(self, text: str) -> None:
        self.warnings.append(text)
        if not self.json:
            click.echo(f"warning: {_redact(text)}", err=True)

    def note(self, text: str) -> None:
        if not self.json:
            click.echo(_redact(text), err=True)


@dataclass
class Discovery:
    """What EDH records about the cluster under ``/edh/<cluster_id>/`` (non-secret values only)."""

    prefix: str
    region: str | None = None
    version: str | None = None
    vpc_id: str | None = None
    subnets: list = field(default_factory=list)      # [{"id", "az", "az_id"}]
    load_balancer: str | None = None                 # LoadBalancerDNSName as recorded
    controller_url: str | None = None                # ControllerWebUIUrl as recorded
    allowed: list = field(default_factory=list)      # DCVAllowedInstances
    denied: list = field(default_factory=list)       # DCVDeniedInstances
    roles: dict = field(default_factory=dict)
    ready: bool | None = None                        # cdk_completed

    def portal_hosts(self) -> set:
        hosts = set()
        for value in (self.load_balancer, self.controller_url):
            host = _host_of(value)
            if host:
                hosts.add(host)
        return hosts

    def view(self) -> dict:
        return {"prefix": f"{self.prefix}/configuration", "ready": self.ready, "vpc_id": self.vpc_id,
                "portal": {"load_balancer_dns_name": self.load_balancer, "controller_web_ui_url": self.controller_url},
                "dcv_instances": {"allowed": list(self.allowed), "denied": list(self.denied)},
                "roles": dict(self.roles)}


@dataclass
class _Options:
    cluster_id: str | None
    endpoint: str | None
    region: str | None
    profile: str | None
    ca_bundle: str | None
    acm_arn: str | None
    pin: str | None
    project: str | None
    availability: str | None
    discover: bool
    dry_run: bool
    timeout: float
    refresh: bool = False
    pai_project: str | None = None


# ---------------------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------------------

def _redact(text: Any) -> str:
    from pai.edh.credentials import redact

    return redact(str(text))


def _text(value: Any) -> str | None:
    value = str(value).strip() if value is not None else ""
    return value or None


def _host_of(value: Any) -> str | None:
    """Host name of a recorded portal value: a bare host, ``host:port`` or a URL; lower case, no final dot."""
    value = _text(value)
    if not value:
        return None
    try:
        host = urlsplit(value if "://" in value else f"https://{value}").hostname or ""
    except ValueError:
        return None
    return host.lower().rstrip(".") or None


def endpoint_from_record(value: Any) -> str | None:
    """``https://host[:port]`` from a value EDH records (``LoadBalancerDNSName``, ``ControllerWebUIUrl``)."""
    value = _text(value)
    if not value:
        return None
    try:
        parts = urlsplit(value if "://" in value else f"https://{value}")
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    try:
        return cfg.validate_endpoint(f"https://{netloc}" + (f":{port}" if port else ""))
    except cfg.EdhConfigError:
        return None


def parse_list(value: Any) -> list:
    """A list EDH stores as text: a Python literal (``['a', 'b']``), JSON, or comma-separated values."""
    text = _text(value)
    if not text:
        return []
    items = None
    if text.startswith("[") and len(text) <= 16384:
        for parse in (json.loads, lambda t: json.loads(t.replace("'", '"')), ast.literal_eval):
            try:
                items = parse(text)
                break
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                continue
    if not isinstance(items, (list, tuple)):
        items = text.strip("[]").split(",")
    return [s for s in (str(i).strip().strip("'\"").strip() for i in items) if s]


def _aws_error(exc: BaseException) -> tuple:
    """(error code, is an authentication or permission problem)."""
    response = getattr(exc, "response", None)
    code = (response.get("Error") or {}).get("Code") if isinstance(response, Mapping) else None
    name = type(exc).__name__
    code = str(code or name)
    return code, code in _DENIED or name in _AUTH_ERRORS


def check_desktop_types(types, allowed, denied) -> list:
    """Each desktop type against the cluster's DCV allow and deny lists (EDH's wildcard patterns)."""
    rows = []
    for name in types:
        lowered = str(name).lower()
        deny = next((p for p in denied if fnmatchcase(lowered, str(p).lower())), None)
        allow = next((p for p in allowed if fnmatchcase(lowered, str(p).lower())), None)
        if deny:
            status = "denied"
        elif allow:
            status = "allowed"
        else:
            status = "not-listed" if allowed else "unknown"
        rows.append({"instance_type": name, "status": status, "pattern": deny or allow})
    return rows


def _block(full: Mapping) -> dict:
    block = full.get("edh") if isinstance(full, Mapping) else None
    return block if isinstance(block, dict) else {}


def _raw(block: Mapping, key: str) -> Any:
    """A key's value in a block, in whichever spelling it is written (camelCase or snake_case)."""
    for name in cfg.key_spellings(block, key):
        return block[name]
    return None


def _config_path() -> Path | None:  # replaced in tests
    return cfg.config_path()


def _aws_session(profile: str | None, region: str | None):
    from pai.edh import credentials  # the shared AWS session factory (the tests replace it)

    return credentials._aws_session(profile, region)


# ---------------------------------------------------------------------------------------------------------
# AWS: session and read-only discovery
# ---------------------------------------------------------------------------------------------------------

def _open_aws(profile: str | None, region: str | None, explicit_profile: bool):
    """``(session, region, reason)``. The session is None when there are no usable AWS credentials."""
    try:
        session = _aws_session(profile, region)
    except ImportError:
        return None, region, "the AWS SDK for Python (boto3) is not installed"
    except Exception as exc:  # noqa: BLE001 - a broken profile only means no AWS
        code, _ = _aws_error(exc)
        if explicit_profile and code == "ProfileNotFound":
            raise InitError(EXIT_USAGE, f"the AWS profile {profile!r} does not exist",
                            hint="Pass an existing profile with --profile, or none for the default chain.") from None
        return None, region, f"the AWS configuration cannot be used ({code})"
    try:
        found = session.get_credentials()
    except Exception as exc:  # noqa: BLE001 - expired SSO sessions and similar
        code, _ = _aws_error(exc)
        return None, region, f"the AWS credentials cannot be used ({code})"
    if found is None:
        return None, region, "no AWS credentials"
    return session, region or _text(getattr(session, "region_name", None)), None


def _get_parameters(ssm, names) -> dict:
    """``{name: value}`` of the String parameters among ``names`` that exist (SecureStrings are skipped)."""
    names, values = list(names), {}
    for start in range(0, len(names), SSM_BATCH):
        reply = ssm.get_parameters(Names=names[start:start + SSM_BATCH], WithDecryption=False) or {}
        for param in reply.get("Parameters") or []:
            if isinstance(param, Mapping) and param.get("Type", "String") != "SecureString":
                values[str(param.get("Name") or "")] = param.get("Value")
    return values


def _zones(session, region: str, subnet_ids: list, vpc_id: str | None, run: _Run) -> list:
    """Each EDH subnet with its AZ name and AZ ID (``ec2:DescribeSubnets``); without zones if EC2 says no."""
    if not subnet_ids:
        return []
    try:
        reply = session.client("ec2", region_name=region).describe_subnets(SubnetIds=list(subnet_ids)) or {}
    except Exception as exc:  # noqa: BLE001 - optional detail
        code, _ = _aws_error(exc)
        run.warn(f"cannot read the Availability Zones of EDH's subnets ({code}): they are recorded without zones; "
                 "allow ec2:DescribeSubnets and run init again")
        return [{"id": s, "az": None, "az_id": None} for s in subnet_ids]
    found = {s.get("SubnetId"): s for s in reply.get("Subnets") or [] if isinstance(s, Mapping)}
    subnets = []
    for subnet_id in subnet_ids:
        item = found.get(subnet_id) or {}
        if not item:
            run.warn(f"EC2 does not list EDH's subnet {subnet_id}")
        elif vpc_id and item.get("VpcId") and item["VpcId"] != vpc_id:
            run.warn(f"EDH's subnet {subnet_id} is not in EDH's VPC {vpc_id}")
        subnets.append({"id": subnet_id, "az": _text(item.get("AvailabilityZone")),
                        "az_id": _text(item.get("AvailabilityZoneId"))})
    return subnets


def discover(session, cluster_id: str, region: str, run: _Run, region_source: str | None = None) -> Discovery:
    """Read EDH's record of the cluster read-only. Raises InitError: 3 refused, 4 nothing there, 5 other errors."""
    prefix = f"/edh/{cluster_id}"
    where = f"{region} (from {region_source})" if region_source else region
    run.note(f"Reading {prefix}/configuration in {region}, read-only"
             + (f" (Region from {region_source})" if region_source else "") + " ...")
    names = [f"{prefix}/configuration/{key}" for key in DISCOVERED_KEYS]
    try:
        ssm = session.client("ssm", region_name=region)
        found = _get_parameters(ssm, names)
    except Exception as exc:  # noqa: BLE001
        code, auth = _aws_error(exc)
        if auth:
            raise InitError(EXIT_AUTH, f"cannot read {prefix}/configuration in {where} ({code})",
                            hint=f"Your AWS identity needs ssm:GetParameters on parameter{prefix}/* (read-only). "
                                 "Or pass --endpoint https://<portal-host> --no-discover.") from None
        raise InitError(EXIT_EDH_ERROR, f"reading {prefix}/configuration in {where} failed ({code})",
                        hint="Retry; or pass --endpoint https://<portal-host> --no-discover.") from None
    values = {key: found[name] for key, name in zip(DISCOVERED_KEYS, names) if name in found}
    if not values:
        raise InitError(EXIT_NOT_FOUND, f"no EDH cluster {cluster_id} in {where}: {prefix}/configuration holds none "
                                        "of the keys EDH writes, for this AWS account",
                        hint="Check --cluster-id, the Region (--region) and the AWS account of your credentials "
                             "(--profile). EDH and PAI share one account and Region.")
    disc = Discovery(prefix=prefix)
    try:
        ready = _get_parameters(ssm, [f"{prefix}/{READY_KEY}"]).get(f"{prefix}/{READY_KEY}")
        disc.ready = None if ready is None else str(ready).strip().lower() == "true"
    except Exception:  # noqa: BLE001 - readiness is a hint only
        disc.ready = None
    edh_cluster = _text(values.get("ClusterId"))
    if edh_cluster and edh_cluster != cluster_id:
        raise InitError(EXIT_USAGE, f"{prefix}/configuration/ClusterId names {edh_cluster}, not {cluster_id}")
    disc.region = _text(values.get("Region")) or region
    if disc.region != region:
        raise InitError(EXIT_USAGE, f"EDH cluster {cluster_id} runs in {disc.region}, but your AWS session reads "
                                    f"{where}", hint=f"EDH and PAI share one account and Region: pass --region "
                                                     f"{disc.region}.")
    disc.version = _text(values.get("Version"))
    disc.vpc_id = _text(values.get("VpcId"))
    if disc.vpc_id and not cfg.VPC_ID_RE.match(disc.vpc_id):
        run.warn(f"EDH records an unexpected VPC id {disc.vpc_id!r}; it is not recorded")
        disc.vpc_id = None
    subnet_ids = []
    for item in parse_list(values.get("PrivateSubnets")):
        if cfg.SUBNET_ID_RE.match(item):
            subnet_ids.append(item)
        else:
            run.warn(f"EDH lists an unexpected private subnet {item!r}; it is not recorded")
    if not subnet_ids:
        run.warn(f"EDH records no private subnets ({prefix}/configuration/PrivateSubnets)")
    disc.subnets = _zones(session, region, subnet_ids, disc.vpc_id, run)
    disc.load_balancer = _text(values.get("LoadBalancerDNSName"))
    disc.controller_url = _text(values.get("ControllerWebUIUrl"))
    disc.allowed = parse_list(values.get("DCVAllowedInstances"))
    disc.denied = parse_list(values.get("DCVDeniedInstances"))
    disc.roles = {name: _text(values.get(key)) for name, key in ROLE_KEYS if _text(values.get(key))}
    return disc


# ---------------------------------------------------------------------------------------------------------
# The PAI deployment (--refresh): PAI-owned parameters under /<project>/edh/
# ---------------------------------------------------------------------------------------------------------

DEFAULT_PAI_PROJECT = "physical-ai"
PAI_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")   # edh-on-aws/infra: project_name
CATALOG_SUMMARY_SCHEMA = "pai.edh/job-catalog-deployment-v1"
EKS_SCHEMA = "pai-edh-eks/1"
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
LOG_GROUP_RE = re.compile(r"^[A-Za-z0-9_./#-]{1,512}$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,27}$")
QUEUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
SKIP_RE = re.compile(r"^[a-z][a-z-]{1,31}$")


def _json_value(text: Any) -> dict:
    try:
        value = json.loads(text or "")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _sub(block: Mapping, key: str) -> dict:
    value = _raw(block, key)
    return dict(value) if isinstance(value, Mapping) else {}


def _set(target: dict, key: str, value: Any) -> None:
    """Set a camelCase key, replacing a snake_case spelling of it; an unset value removes it."""
    for name in cfg.key_spellings(target, key):
        target.pop(name, None)
    if value not in (None, "", [], {}):
        target[key] = value


def pai_deployment(session, region: str, project: str, cluster_id: str, block: Mapping, run: _Run) -> tuple:
    """``(updates, summary)``: the team blocks batch, runs, catalog and eks from the PAI deployment's parameters.

    Read-only, with the caller's AWS credentials. A parameter that does not exist leaves its blocks as they are.
    """
    ssm = session.client("ssm", region_name=region)
    updates, summary = {}, {"project": project, "job_catalog": None, "eks_clusters": []}
    name = f"/{project}/edh/job-catalog"
    try:
        found = _get_parameters(ssm, [name]).get(name)
    except Exception as exc:  # noqa: BLE001
        code, auth = _aws_error(exc)
        raise InitError(EXIT_AUTH if auth else EXIT_EDH_ERROR, f"cannot read {name} ({code})",
                        hint=f"--refresh needs ssm:GetParameters on parameter/{project}/edh/* (read-only).") from None
    catalog = _json_value(found)
    if found is None:
        run.warn(f"{name} does not exist: the training-job catalog is not deployed (edh.batch, edh.runs and "
                 "edh.catalog stay as they are)")
    elif catalog.get("schema") != CATALOG_SUMMARY_SCHEMA:
        run.warn(f"{name} has an unknown schema; it is not used (update the pai CLI)")
    else:
        batch, runs, cat = _sub(block, "batch"), _sub(block, "runs"), _sub(block, "catalog")
        front = catalog.get("batch") if isinstance(catalog.get("batch"), Mapping) else {}
        prefix, group = _text(front.get("name_prefix")), _text(front.get("log_group"))
        queues = sorted(str(q) for q in (front.get("queues") or {}).values() if QUEUE_RE.match(str(q)))
        _set(batch, "namePrefix", prefix if prefix and PREFIX_RE.match(prefix) else None)
        _set(batch, "logGroup", group if group and LOG_GROUP_RE.match(group) else None)
        current = _text(_raw(batch, "defaultQueue"))
        _set(batch, "defaultQueue", current if current in queues else (queues[0] if len(queues) == 1 else None))
        buckets = catalog.get("buckets") if isinstance(catalog.get("buckets"), Mapping) else {}
        for key, field_name in (("records", "recordsBucket"), ("outputs", "outputsBucket"), ("models", "modelsBucket")):
            value = _text(buckets.get(key))
            _set(runs, field_name, value if value and BUCKET_RE.match(value) else None)
        skipped = {}
        for entry_id, state in sorted((catalog.get("entries") or {}).items()):
            reason = _text((state or {}).get("batch")) if isinstance(state, Mapping) else None
            if reason and reason not in ("deployed", "none") and SKIP_RE.match(reason):
                skipped[str(entry_id)] = {"batch": reason}
        _set(cat, "skipped", skipped)
        if project != DEFAULT_PAI_PROJECT:
            _set(cat, "project", project)
        updates.update(batch=batch, runs=runs, catalog=cat)
        summary["job_catalog"] = {"queues": queues, "skipped": sorted(skipped),
                                  "deployed": sorted(k for k, v in (catalog.get("entries") or {}).items()
                                                     if isinstance(v, Mapping) and v.get("batch") == "deployed")}
    path = f"/{project}/edh/eks/"
    metadatas = []
    try:
        token = None
        while True:
            kwargs = {"Path": path, "Recursive": False, "WithDecryption": False, "MaxResults": 10}
            if token:
                kwargs["NextToken"] = token
            page = ssm.get_parameters_by_path(**kwargs) or {}
            for param in page.get("Parameters") or []:
                meta = _json_value(param.get("Value"))
                if meta.get("schema") == EKS_SCHEMA and cluster_id in (meta.get("edh_cluster_ids") or []) \
                        and meta.get("ready") is True:
                    metadatas.append(meta)
            token = page.get("NextToken")
            if not token:
                break
    except Exception as exc:  # noqa: BLE001
        code, auth = _aws_error(exc)
        raise InitError(EXIT_AUTH if auth else EXIT_EDH_ERROR, f"cannot read {path}* ({code})",
                        hint=f"--refresh needs ssm:GetParametersByPath on parameter{path}* (read-only).") from None
    from pai.edh import eks_backend

    default = _text(_raw(_sub(block, "eks"), "defaultCluster"))
    eks = eks_backend.team_block(metadatas, default_cluster=default) if metadatas else {}
    updates["eks"] = eks
    summary["eks_clusters"] = sorted((eks.get("clusters") or {}).keys())
    return updates, summary


# ---------------------------------------------------------------------------------------------------------
# Certificate trust
# ---------------------------------------------------------------------------------------------------------

def _probe(settings, timeout: float):
    """One anonymous ``GET /ping`` on a connection that pai.edh.tls verified first: ``(status, body)``."""
    from pai import __version__
    from pai.edh.client import HttpsTransport

    transport = HttpsTransport(settings)
    headers = {"Accept": "text/plain, text/html;q=0.9, */*;q=0.1", "User-Agent": f"pai-cli/{__version__} (edh)"}
    status, _headers, body = transport.send("GET", PING_PATH, headers, None, timeout, PING_MAX_BYTES)
    return status, body


def _system_store_empty() -> bool:
    try:
        return ssl.create_default_context().cert_store_stats().get("x509_ca", 0) == 0
    except Exception:  # noqa: BLE001
        return False


def _reason(message: str) -> str:
    text = str(message or "")
    match = _REASON_RE.search(text)
    reason = match.group(1) if match else text
    reason = re.sub(r"\s*\(_ssl\.c:\d+\)", "", reason)
    reason = re.sub(r"^\[SSL: [A-Z0-9_]+\]\s*", "", reason).strip().rstrip(".")
    return reason or "verification failed"


def verify_portal(endpoint: str, cluster_id: str, trust: dict, mode: str, source: str, timeout: float,
                  run: _Run, configured: Mapping) -> bool:
    """Check the portal with the chosen trust mode. True when EDH answered ``/ping``; raises InitError."""
    from pai.edh.client import EdhProtocolError, EdhTimeoutError, EdhTransportError

    settings = cfg.EdhSettings(cluster_id=cluster_id, endpoint=endpoint, user=None, **trust)
    where = urlsplit(endpoint).netloc
    run.note(f"Checking the portal certificate of {where} ({source}) ...")
    try:
        status, body = _probe(settings, timeout)
    except EdhTransportError as exc:
        if not getattr(exc, "tls", False):
            raise InitError(EXIT_TRANSPORT, f"cannot reach the portal {where}: {exc.message}",
                            hint="Run init from a network that the EDH portal admits (its client CIDRs or prefix "
                                 "lists, or your VPN), or check --endpoint. Nothing was written.") from None
        reason = _reason(exc.message)
        if mode == "pin":
            raise InitError(EXIT_TRANSPORT, f"the certificate of {where} does not match the pin from {source}; "
                                            "nothing was sent", hint=PIN_HINT) from None
        if mode == "ca-bundle":
            raise InitError(EXIT_TRANSPORT, f"the certificate of {where} does not verify against the CA bundle "
                                            f"{source} ({reason}); nothing was sent",
                            hint="Use the PEM file of the CA that signed the portal certificate. For EDH's default "
                                 "certificate use --tls-pin-from-acm or --tls-pin-sha256 instead.") from None
        hint = OPTIONS_HINT
        if _system_store_empty():
            hint += (" Your Python has no CA certificates, so it trusts no certificate (python.org builds on macOS: "
                     "run their Install Certificates command).")
        held = [f"edh.{k}" for k in ("tlsPinSha256", "caBundle") if _text(_raw(configured, k))]
        if held:
            hint += f" config.json holds {' and '.join(held)}: pass it again if it still applies to this portal."
        raise InitError(EXIT_USAGE, f"the certificate of {where} is not publicly trusted ({reason}): init needs one "
                                    "of --tls-pin-from-acm, --tls-pin-sha256 or --ca-bundle", hint=hint) from None
    except EdhTimeoutError:
        run.warn(f"the certificate of {where} is verified, but the portal did not answer GET {PING_PATH} within "
                 f"{timeout:g} s")
        return False
    except EdhProtocolError as exc:
        status, body = getattr(exc, "status", None), b""
    answered = status == 200 and bytes(body or b"").strip().lower().startswith(b"alive")
    if not answered:
        run.warn(f"the certificate of {where} is verified, but the portal answered GET {PING_PATH} with HTTP "
                 f"{status}, not like an EDH portal: check the endpoint")
    return answered


def portable_ca_bundle(given: str, config_dir: Path | None) -> tuple:
    """``(path to verify with now, value for edh.caBundle, warning or None)`` for ``--ca-bundle``.

    The team commits ``edh.caBundle``, so the value must work on every engineer's computer: ``~/...`` stays as
    given, a file inside the checkout is stored relative to the folder of config.json (``load_settings`` resolves
    it from there), a file in the home directory as ``~/...``. Anything else keeps its absolute path, with a
    warning: every computer then needs the file at that path."""
    shown = given.strip()
    absolute = os.path.abspath(os.path.expanduser(shown))
    if shown.startswith("~"):
        return absolute, shown, None
    if config_dir is not None:
        base = os.path.realpath(str(config_dir))
        real = os.path.realpath(absolute)
        if real.startswith(base + os.sep):
            return absolute, os.path.relpath(real, base).replace(os.sep, "/"), None
    home = os.path.realpath(os.path.expanduser("~"))
    real = os.path.realpath(absolute)
    if home not in ("", os.sep) and real.startswith(home + os.sep):
        return absolute, "~/" + os.path.relpath(real, home).replace(os.sep, "/"), None
    return absolute, absolute, (f"edh.caBundle {absolute} lies outside your home directory and this checkout: every "
                                "computer of the team needs the CA file at exactly that path (or each engineer sets "
                                f"{cfg.ENV_CA_BUNDLE})")


def _trust_choice(opts: _Options, profile: str | None, run: _Run, config_dir: Path | None = None) -> tuple:
    """``(settings fields, mode, source, record)`` for the certificate option; reads ACM for a pin from ACM."""
    from pai.edh import tls

    if opts.ca_bundle:
        absolute, recorded, warning = portable_ca_bundle(opts.ca_bundle, config_dir)
        if warning:
            run.warn(warning)
        return {"ca_bundle": absolute}, "ca-bundle", recorded, {"caBundle": recorded}
    if opts.pin:
        pin = tls.normalize_pin(opts.pin)
        return {"tls_pin_sha256": pin}, "pin", "--tls-pin-sha256", {"tlsPinSha256": pin}
    if opts.acm_arn:
        arn = opts.acm_arn.strip()
        run.note("Reading the portal certificate from AWS Certificate Manager (read-only) ...")
        try:
            pin = tls.pin_from_acm(arn, profile=profile)
        except cfg.EdhConfigError as exc:
            raise InitError(EXIT_USAGE, str(exc)) from None
        except ImportError:
            raise InitError(EXIT_USAGE, "--tls-pin-from-acm needs the AWS SDK for Python (boto3) and AWS credentials",
                            hint="Or pass the pin that `pai edh admin tls-pin --from-acm <arn>` printed elsewhere: "
                                 "--tls-pin-sha256 <sha256>.") from None
        except Exception as exc:  # noqa: BLE001 - AWS errors
            code, auth = _aws_error(exc)
            raise InitError(EXIT_AUTH if auth else EXIT_EDH_ERROR,
                            f"cannot read the certificate from AWS Certificate Manager ({code})",
                            hint="Needs AWS credentials with acm:GetCertificate on that certificate; or pass the pin "
                                 "read out of band: --tls-pin-sha256 <sha256>.") from None
        return {"tls_pin_sha256": pin}, "pin", "the ACM certificate", {"tlsPinSha256": pin, "tlsCertAcmArn": arn}
    return {}, "system", "the system trust store", {}


# ---------------------------------------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------------------------------------

def _without_team_keys(full: Mapping, cluster_id: str | None) -> dict:
    stripped = json.loads(json.dumps(full))
    block = _block(stripped)
    targets = [block]
    clusters = block.get("clusters")
    if cluster_id and isinstance(clusters, dict) and isinstance(clusters.get(cluster_id), dict):
        targets.append(clusters[cluster_id])
    for target in targets:
        for key in cfg.TEAM_KEYS:
            for name in cfg.key_spellings(target, key):
                target.pop(name, None)
    return stripped


def _current_settings(full: Mapping, cluster_id: str, run: _Run):
    """The settings as they resolve today (no remembered login). A broken team key does not stop init."""
    try:
        return cfg.load_settings(cluster_id, config=full, remembered=False)
    except cfg.EdhConfigError as first:
        try:
            settings = cfg.load_settings(cluster_id, config=_without_team_keys(full, cluster_id), remembered=False)
        except cfg.EdhConfigError as exc:
            raise InitError(EXIT_USAGE, f"the EDH settings are invalid: {exc}",
                            hint="Fix the value in config.json (or the PAI_EDH_* variable) and run init again.") from None
        run.warn(f"the current EDH settings are invalid ({first}); init replaces the settings it manages")
        return settings


def _region_and_source(opts: _Options, full: Mapping, cluster_id: str) -> tuple:
    """The configured Region and where it comes from (same order as pai.edh.config.load_settings)."""
    if opts.region:
        return opts.region, "--region"
    block = _block(full)
    clusters = block.get("clusters") if isinstance(block.get("clusters"), dict) else {}
    override = clusters.get(cluster_id) if isinstance(clusters.get(cluster_id), dict) else {}
    for where, value in ((f"edh.clusters.{cluster_id}.region", _raw(override, "region")),
                         ("edh.region", _raw(block, "region")),
                         ("AWS_DEFAULT_REGION", os.environ.get("AWS_DEFAULT_REGION")),
                         ("aws.region in config.json",
                          (full.get("aws") or {}).get("region") if isinstance(full.get("aws"), Mapping) else None)):
        if _text(value):
            return _text(value), where
    return None, None


def _validate(opts: _Options) -> None:
    from pai.edh import tls

    chosen = [name for name, value in (("--ca-bundle", opts.ca_bundle), ("--tls-pin-from-acm", opts.acm_arn),
                                       ("--tls-pin-sha256", opts.pin)) if value]
    if len(chosen) > 1:
        raise InitError(EXIT_USAGE, f"choose one certificate option, not {' and '.join(chosen)}")
    if opts.pin:
        tls.normalize_pin(opts.pin)  # EdhConfigError: exit 2
    if opts.ca_bundle and not os.path.isfile(os.path.expanduser(opts.ca_bundle.strip())):
        raise InitError(EXIT_USAGE, f"--ca-bundle {opts.ca_bundle!r} is not a readable file")
    if opts.endpoint:
        opts.endpoint = cfg.validate_endpoint(opts.endpoint)
    if opts.region and not REGION_RE.match(opts.region):
        raise InitError(EXIT_USAGE, f"--region {opts.region!r} is not an AWS Region name")
    if opts.project is not None and not PROJECT_RE.match(opts.project.strip()):
        raise InitError(EXIT_USAGE, f"--project {opts.project!r}: use letters, digits, '.', '_' and '-'")
    if not opts.discover and not opts.endpoint:
        raise InitError(EXIT_USAGE, "--no-discover needs --endpoint https://<portal-host>")
    if opts.refresh and not opts.discover:
        raise InitError(EXIT_USAGE, "--refresh reads the PAI deployment with your AWS credentials: drop --no-discover")
    if opts.pai_project is not None and not PAI_PROJECT_RE.match(opts.pai_project.strip()):
        raise InitError(EXIT_USAGE, f"--pai-project {opts.pai_project!r} is not a PAI project name (project_name of "
                                    "edh-on-aws/infra: lowercase letters, digits and '-')")
    if opts.timeout <= 0:
        raise InitError(EXIT_USAGE, "--timeout must be positive")


def _endpoint(opts: _Options, disc: Discovery | None, run: _Run) -> tuple:
    """``(endpoint, where it comes from)``."""
    if disc is None:
        return opts.endpoint, "--endpoint"
    hosts = disc.portal_hosts()
    if opts.endpoint:
        host = (urlsplit(opts.endpoint).hostname or "").lower().rstrip(".")
        if hosts and host not in hosts:
            raise InitError(EXIT_USAGE, f"EDH records the portal of this cluster as {', '.join(sorted(hosts))}, not "
                                        f"{host}", hint="Leave out --endpoint to use EDH's own entry: `pai edh login` "
                                                        "refuses a portal that EDH does not record. EDH's documented "
                                                        "procedure for a DNS name and certificate updates "
                                                        f"{disc.prefix}/configuration/LoadBalancerDNSName.")
        if not hosts:
            run.warn("EDH records no portal address for the cluster, so --endpoint is not checked against it")
        return opts.endpoint, "--endpoint, recorded by EDH" if hosts else "--endpoint"
    endpoint = endpoint_from_record(disc.load_balancer)
    if endpoint:
        return endpoint, "EDH's LoadBalancerDNSName"
    endpoint = endpoint_from_record(disc.controller_url)
    if endpoint:
        run.warn("EDH records no load balancer name, so the portal is the controller's own listener "
                 "(ControllerWebUIUrl): it is usually reachable only from inside EDH's VPC; pass --endpoint with "
                 "the portal's DNS name if your team uses one")
        return endpoint, "EDH's ControllerWebUIUrl"
    raise InitError(EXIT_USAGE, f"EDH records no portal address under {disc.prefix}/configuration",
                    hint="Pass --endpoint https://<portal-host> (the address of your EDH portal).")


def _desktop_types(settings) -> list:
    types = [settings.instance_type, *(settings.fallback_instance_types or ()),
             (settings.reserved or {}).get("instance_type")]
    seen = []
    for name in types:
        if isinstance(name, str) and name.strip() and name.strip() not in seen:
            seen.append(name.strip())
    return seen


def _environment_overrides(run: _Run, updates: Mapping) -> None:
    for variable, key in ((cfg.ENV_CLUSTER, "clusterId"), (cfg.ENV_ENDPOINT, "endpoint"),
                          (cfg.ENV_TLS_PIN, "tlsPinSha256"), (cfg.ENV_CA_BUNDLE, "caBundle")):
        value = _text(os.environ.get(variable))
        if value and value != _text(updates.get(key)):
            run.warn(f"{variable} is set in your environment and overrides edh.{key} for your own commands")


def run_init(opts: _Options, run: _Run, group_cluster_id: str | None = None) -> tuple:
    """Do the work of `pai edh init`. Returns ``(data, lines)``; raises InitError."""
    _validate(opts)
    path = _config_path()
    if path is None or not path.is_file():
        if not opts.dry_run:
            raise InitError(EXIT_USAGE, "no config.json found: run pai edh init in a clone of the repository "
                                        "(pip install -e .)", hint="--dry-run prints the edh block without one.")
        text, full = None, {}
    else:
        text, full = cfg.read_config_file(path)
    block = _block(full)
    configured_cluster = _text(_raw(block, "clusterId"))
    cluster_id = (_text(opts.cluster_id) or _text(group_cluster_id) or _text(os.environ.get(cfg.ENV_CLUSTER))
                  or configured_cluster)
    if not cluster_id:
        raise InitError(EXIT_USAGE, "no EDH cluster id",
                        hint="Pass --cluster-id <cluster_id>: the id EDH was installed with (its SSM parameters are "
                             "under /edh/<cluster_id>/).")
    if not cfg.CLUSTER_ID_RE.match(cluster_id):
        raise InitError(EXIT_USAGE, f"invalid EDH cluster id {cluster_id!r}: expected edh- followed by letters and "
                                    "digits")
    settings = _current_settings(full, cluster_id, run)
    profile = _text(opts.profile) or settings.aws_profile
    region, region_source = _region_and_source(opts, full, cluster_id)

    session, aws_reason = None, None
    if opts.discover:
        session, region_used, aws_reason = _open_aws(profile, region, bool(opts.profile))
        if session is not None and not region and region_used:
            region, region_source = region_used, "the AWS profile"
    disc = None
    if opts.discover:
        if session is None:
            if not opts.endpoint:
                raise InitError(EXIT_USAGE, f"nothing can be discovered: {aws_reason}",
                                hint="Sign in to AWS (read-only access to EDH's SSM parameters is enough), or pass "
                                     "--endpoint https://<portal-host> (the address of your EDH portal).")
            run.warn(f"{aws_reason}: nothing is discovered; the portal comes from --endpoint")
        elif not region:
            if not opts.endpoint:
                raise InitError(EXIT_USAGE, "no AWS Region for the discovery: the CLI does not guess one",
                                hint="Pass --region <region> (EDH's Region), or set AWS_DEFAULT_REGION.")
            run.warn("no AWS Region: nothing is discovered; the portal comes from --endpoint")
        else:
            try:
                disc = discover(session, cluster_id, region, run, region_source)
            except InitError as exc:
                if exc.code not in (EXIT_AUTH, EXIT_EDH_ERROR) or not opts.endpoint:
                    raise
                run.warn(f"{exc.message}: nothing is discovered; the portal comes from --endpoint")
    if disc is not None and disc.ready is False:
        run.warn(f"EDH cluster {cluster_id} has not finished installing ({disc.prefix}/{READY_KEY} is not true)")
    if disc is not None and disc.version and not SUPPORTED_RELEASE_RE.match(disc.version):
        run.warn(f"EDH {disc.version} is not a tested release (tested: {TESTED_RELEASE}); run `pai edh doctor --aws`")

    endpoint, endpoint_source = _endpoint(opts, disc, run)
    trust, mode, source, record = _trust_choice(opts, profile, run, path.parent if path is not None else None)
    answered = verify_portal(endpoint, cluster_id, trust, mode, source, opts.timeout, run, block)
    if mode == "pin":
        run.note("A certificate pin breaks when the portal certificate is replaced; a trusted certificate and DNS "
                 "name on the portal remain the recommended setup.")

    # The team keys. Certificate keys always follow the chosen trust mode.
    updates = {"clusterId": cluster_id, "endpoint": endpoint, "caBundle": record.get("caBundle", ""),
               "tlsPinSha256": record.get("tlsPinSha256", ""), "tlsCertAcmArn": record.get("tlsCertAcmArn", "")}
    if mode == "pin" and not opts.acm_arn and record.get("tlsPinSha256") == (settings.tls_pin_sha256 or "") \
            and settings.tls_cert_acm_arn and configured_cluster == cluster_id:
        updates["tlsCertAcmArn"] = settings.tls_cert_acm_arn  # the same pin: keep where it came from
    region_written = None
    if disc is not None:
        region_written = disc.region
        updates.update(region=disc.region, version=disc.version or "", vpcId=disc.vpc_id or "",
                       desktopSubnets=[{k: v for k, v in (("id", s["id"]), ("az", s["az"]), ("azId", s["az_id"]))
                                        if v} for s in disc.subnets])
    elif opts.region:
        region_written = opts.region
        updates["region"] = opts.region
    if configured_cluster and configured_cluster != cluster_id:
        run.warn(f"the configured cluster {configured_cluster} is replaced by {cluster_id}")
        if disc is None:
            updates.update(version="", vpcId="", desktopSubnets=[])
            if not opts.region and region:
                run.warn(f"edh.region stays {region}: pass --region if {cluster_id} runs elsewhere")
    if opts.project:
        updates["project"] = opts.project.strip()
    deployment = None
    if opts.refresh:
        if session is None or disc is None:
            raise InitError(EXIT_USAGE, "--refresh needs AWS credentials and EDH's record of the cluster: "
                                        f"{aws_reason or 'nothing was discovered'}",
                            hint="Sign in to AWS with read access to /edh/<cluster_id>/ and /<project>/edh/ in SSM.")
        project = (_text(opts.pai_project) or _text(_raw(_sub(block, "catalog"), "project")) or DEFAULT_PAI_PROJECT)
        found, deployment = pai_deployment(session, disc.region or region, project, cluster_id, block, run)
        updates.update(found)
    if opts.availability:
        from pai.edh import availability

        updates["availabilityDefault"] = availability.normalize_option(opts.availability)

    rows = []
    if disc is not None:
        rows = check_desktop_types(_desktop_types(settings), disc.allowed, disc.denied)
        for row in rows:
            if row["status"] == "denied":
                run.warn(f"desktop type {row['instance_type']} matches the cluster's DCV deny list ({row['pattern']}): "
                         "the cluster's setup excludes it from desktops; choose another type in edh.instanceType "
                         "or edh.fallbackInstanceTypes")
            elif row["status"] == "not-listed":
                run.warn(f"desktop type {row['instance_type']} is not in the cluster's DCV allow list, from which "
                         "EDH's default desktop profile was created: desktops of this type need a profile that "
                         "allows it")
        reserved_subnet = (settings.reserved or {}).get("subnet_id")
        if reserved_subnet and reserved_subnet not in {s["id"] for s in disc.subnets}:
            run.warn(f"edh.reserved.subnetId {reserved_subnet} is not one of EDH's private subnets: reserved desktops "
                     "need EDH's desktop subnet in the reservation's Availability Zone")
    if _text(_raw(block, "user")):
        run.warn("edh.user is set in config.json: user names do not belong in the team's settings (each engineer's "
                 "`pai edh login` remembers theirs); init leaves it unchanged")
    _environment_overrides(run, updates)

    try:
        new_full, changes = cfg.updated_config(full, updates, cluster_id=cluster_id)
    except cfg.EdhConfigError as exc:  # a value that looks like a secret, never expected
        raise InitError(EXIT_USAGE, str(exc)) from None
    name = path.name if path is not None else "config.json"
    if not changes:
        diff = []
    elif text is not None:
        diff = cfg.text_diff(text, cfg.render_config(new_full), name)
    else:
        diff = cfg.edh_block_diff(full, new_full, name)
    written = False
    if changes and not opts.dry_run:
        try:
            cfg.write_config(path, new_full, expected_text=text)
        except cfg.ConfigChangedError as exc:
            raise InitError(EXIT_CONFLICT, str(exc), hint="Run pai edh init again.") from None
        except OSError as exc:
            raise InitError(EXIT_USAGE, f"cannot write {path}: {exc.strerror or exc}") from None
        written = True

    subnets = [{"id": s["id"], "az": s["az"], "az_id": s["az_id"]} for s in (disc.subnets if disc else [])]
    doctor = "pai edh doctor --aws" if session is not None else "pai edh doctor"
    next_steps = [doctor, "pai edh admin bundle render", "pai edh login --user <your EDH user name>"]
    data = {
        "cluster_id": cluster_id, "region": region_written or region, "endpoint": endpoint,
        "version": disc.version if disc else None, "tls_mode": mode,
        "tls": {"mode": mode, "source": source, "verified": True, "edh_answered": answered},
        "endpoint_source": endpoint_source, "region_source": "EDH" if disc else region_source,
        "discovered": disc is not None, "discovery": disc.view() if disc else None,
        "vpc_id": disc.vpc_id if disc else None, "desktop_subnets": subnets, "desktop_types": rows,
        "config_path": str(path) if path else None,
        "changes": [{"key": key, "old": old, "new": new} for key, old, new in changes],
        "pai_deployment": deployment,
        "written": written, "dry_run": bool(opts.dry_run), "edh_block": new_full.get("edh"),
        "next_steps": next_steps,
    }
    lines = _lines(data, diff, disc, opts)
    return data, lines


def _lines(data: Mapping, diff: list, disc: Discovery | None, opts: _Options) -> list:
    head = f"EDH cluster {data['cluster_id']}"
    if data.get("version"):
        head += f", EDH {data['version']}"
    if data.get("region"):
        head += f", Region {data['region']}"
    if disc is not None:
        head += f" (read from {disc.prefix}/configuration)"
    tls_text = {"system": "publicly trusted (system trust store)", "ca-bundle": f"CA bundle {data['tls']['source']}",
                "pin": f"certificate pin ({data['tls']['source']})"}[data["tls_mode"]]
    lines = [head, f"  portal        {data['endpoint']}  ({data['endpoint_source']})",
             f"  certificate   {tls_text}: verified" + ("" if data["tls"]["edh_answered"] else
                                                          "; the portal did not answer like EDH")]
    if disc is not None:
        if disc.vpc_id:
            lines.append(f"  VPC           {disc.vpc_id}")
        for subnet in data["desktop_subnets"]:
            lines.append(f"  subnet        {subnet['id']}  {subnet['az'] or '?'} ({subnet['az_id'] or '?'})")
        if data["desktop_types"]:
            lines.append("  desktop types " + ", ".join(f"{r['instance_type']} {r['status']}"
                                                         for r in data["desktop_types"]))
    deployment = data.get("pai_deployment")
    if deployment:
        jobs = deployment.get("job_catalog")
        if jobs:
            lines.append(f"  job catalog   {len(jobs['deployed'])} entries on AWS Batch"
                         + (f"; skipped: {', '.join(jobs['skipped'])}" if jobs["skipped"] else "")
                         + f" (/{deployment['project']}/edh/job-catalog)")
        else:
            lines.append(f"  job catalog   not deployed (/{deployment['project']}/edh/job-catalog)")
        clusters = deployment.get("eks_clusters") or []
        lines.append("  EKS           " + (", ".join(clusters) if clusters else "no front door for this cluster"))
    lines.append("")
    if diff:
        lines += diff
    else:
        lines.append("config.json already holds these settings.")
    lines.append("")
    if data["written"]:
        lines.append(f"Wrote the edh block of {data['config_path']}. Commit it to your team's own fork only, never to "
                     "a public repository.")
    elif opts.dry_run:
        lines.append("Dry run: nothing was written. The resulting edh block:")
        lines += cfg.render_config({"edh": data["edh_block"] or {}}).splitlines()
    steps = data["next_steps"]
    lines += ["", "Next steps:",
              f"  1. {steps[0]:<30} checks readiness, release, Region and TLS now (the token after login)",
              f"  2. {steps[1]:<30} the one-time setup, after `terraform apply` in edh-on-aws/infra",
              f"  3. {steps[2]}   each engineer, once per computer"]
    return lines


# ---------------------------------------------------------------------------------------------------------
# click
# ---------------------------------------------------------------------------------------------------------

def _emit(ctx, run: _Run, data: Any, lines: list, error: Mapping | None = None, code: int = EXIT_OK) -> None:
    from pai.edh.output import emit

    if run.json:
        emit(data, "json", command=COMMAND, warnings=run.warnings, error=error, ok=error is None)
    else:
        for line in lines:
            click.echo(_redact(line))
        if error:
            click.echo(f"error: {_redact(error['message'])}", err=True)
            if error.get("hint"):
                click.echo(f"hint: {_redact(error['hint'])}", err=True)
    if code:
        ctx.exit(code)


@click.command(name="init")
@click.option("--cluster-id", "cluster_id", default=None, metavar="ID",
              help="EDH cluster id, the id EDH was installed with (default: pai edh --cluster-id, PAI_EDH_CLUSTER "
                   "or edh.clusterId).")
@click.option("--endpoint", default=None, metavar="URL",
              help="Portal URL https://<host>. Default: EDH's own entry (LoadBalancerDNSName). Required without AWS "
                   "credentials.")
@click.option("--region", default=None, metavar="REGION",
              help="AWS Region of the cluster (default: edh.region, AWS_DEFAULT_REGION, aws.region or the AWS "
                   "profile's Region; never guessed).")
@click.option("--profile", default=None, metavar="NAME",
              help="AWS profile for the read-only discovery (default: edh.awsProfile or the standard chain). Not "
                   "written.")
@click.option("--ca-bundle", "ca_bundle", default=None, metavar="FILE",
              help="PEM file of the private CA that signed the portal certificate; best inside the checkout "
                   "(stored relative to config.json) or the home directory (stored as ~/...).")
@click.option("--tls-pin-from-acm", "acm_arn", default=None, metavar="ARN",
              help="Pin EDH's default certificate: read it from AWS Certificate Manager (acm:GetCertificate).")
@click.option("--tls-pin-sha256", "pin", default=None, metavar="SHA256",
              help="Pin EDH's default certificate by its SHA-256, read out of band (`pai edh admin tls-pin`).")
@click.option("--project", default=None, help="EDH project of the team's desktops (edh.project).")
@click.option("--availability", type=click.Choice(AVAILABILITY_CHOICES), default=None,
              help="The team's default desktop availability (edh.availabilityDefault).")
@click.option("--discover/--no-discover", default=True, show_default=True,
              help="Read EDH's SSM parameters with your AWS credentials; --no-discover needs --endpoint.")
@click.option("--refresh", is_flag=True,
              help="Also read the PAI deployment (/<project>/edh/job-catalog and /<project>/edh/eks/*) and write the "
                   "team blocks edh.batch, edh.runs, edh.catalog and edh.eks. Run it again after the PAI "
                   "administrator changes the deployment.")
@click.option("--pai-project", "pai_project", default=None, metavar="NAME",
              help="project_name of edh-on-aws/infra for --refresh (default: edh.catalog.project or physical-ai).")
@click.option("--dry-run", is_flag=True, help="Print the change and the resulting edh block; write nothing.")
@click.option("--timeout", type=float, default=DEFAULT_TIMEOUT, show_default=True,
              help="Network timeout in seconds for the portal check.")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON document (envelope pai.edh/v1).")
@click.pass_context
def init_cmd(ctx, cluster_id, endpoint, region, profile, ca_bundle, acm_arn, pin, project, availability, discover,
             refresh, pai_project, dry_run, timeout, as_json):
    """Write the team's non-secret EDH settings into config.json once.

    \b
    pai edh init --cluster-id <cluster_id>                            publicly trusted portal certificate
    pai edh init --cluster-id <cluster_id> --tls-pin-from-acm <arn>   EDH's default certificate
    pai edh init --cluster-id <cluster_id> --ca-bundle <ca.pem>       certificate from a private CA
    pai edh init --cluster-id <cluster_id> --endpoint https://<portal-host> --no-discover
    pai edh init --refresh                                            again, with the PAI deployment's team blocks

    With AWS credentials it reads EDH's own record read-only (/edh/<cluster_id>/configuration in SSM and the
    subnets' zones in EC2): Region, portal, release, VPC, desktop subnets with AZ IDs, and the DCV instance allow
    and deny lists. It verifies the portal certificate (no trust on first use, never unverified), shows the change
    as a diff and writes only the edh block: never a token, password, user name or AWS profile. Commit the block
    to your team's own fork, never to a public repository.
    """
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    json_mode = bool(as_json or obj.get("json") or os.environ.get("PAI_EDH_OUTPUT", "").strip().lower() == "json")
    run = _Run(json=json_mode)
    opts = _Options(cluster_id=cluster_id, endpoint=endpoint, region=region, profile=profile, ca_bundle=ca_bundle,
                    acm_arn=acm_arn, pin=pin, project=project, availability=availability, discover=discover,
                    dry_run=dry_run, timeout=timeout, refresh=refresh, pai_project=pai_project)
    try:
        data, lines = run_init(opts, run, obj.get("cluster_id"))
    except InitError as exc:
        error = {"code": EXIT_NAMES.get(exc.code, "usage"), "exit": exc.code, "kind": "init", "message": exc.message}
        if exc.hint:
            error["hint"] = exc.hint
        _emit(ctx, run, None, [], error=error, code=exc.code)
        return
    except cfg.EdhConfigError as exc:
        _emit(ctx, run, None, [], error={"code": "usage", "exit": EXIT_USAGE, "kind": "config", "message": str(exc)},
              code=EXIT_USAGE)
        return
    _emit(ctx, run, data, lines)


def register(group: click.Group) -> None:
    """Register `pai edh init` on the `pai edh` group."""
    group.add_command(init_cmd)
