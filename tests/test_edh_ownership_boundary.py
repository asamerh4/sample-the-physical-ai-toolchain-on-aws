"""Ownership boundary of the EDH integration: no PAI Terraform root writes anything that EDH owns.

PAI and an EDH cluster share an AWS account. EDH owns its VPC and CIDR associations, its subnets, route tables,
NAT gateways and endpoints, its security groups and prefix lists, its IAM roles (and what is attached to them)
and its /edh/<cluster_id>/ configuration. Only the one-time setup changes those: whoever installs EDH and PAI
applies its steps once, with admin rights on the EDH side, the AWS steps through edh-on-aws/operator. This test
parses every Terraform root of the repository with the standard library and fails when a root other than
edh-on-aws/operator would:

- attach or put a policy on a role it does not create (EDH's roles are never created by PAI);
- associate a CIDR with a VPC, add prefix-list entries, accept peering, or adopt default VPC objects;
- add security-group rules to a security group it does not create;
- create subnets, route tables, routes, gateways, endpoints or ACLs in a VPC it does not own. The one exception
  is edh-on-aws/infra, whose PAI-owned private subnets and route tables live in the secondary CIDR that the
  one-time setup associated: never with public IP addresses, never with a route to an internet gateway;
- write SSM parameters under /edh/, or (outside edh-on-aws/infra) read them;
- set EDH's own identity tags (edh:ClusterId, edh:JobOwner, edh:JobProject, edh:NodeType);
- tag an object it does not create (aws_ec2_tag). The one exception is edh-on-aws/infra, which adds exactly
  pai:protected=true and pai:capacity-use=edh-desktops to the capacity reservations that the PAI administrator owns
  and lists in existing_capacity_reservation_ids, after its plan has refused any that EDH created;
- (edh-on-aws/infra) run local or remote commands, import existing objects or call external programs.

The capacity reservations that edh-on-aws/infra creates itself are targeted and carry the same two tags, so the
guardrail protects them and lets EDH launch reserved desktops into them, and into no other pai:protected
reservation. The checker itself is tested in both directions on small synthetic configurations below.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
OPERATOR_ROOT = "edh-on-aws/operator"
EDH_INFRA_ROOT = "edh-on-aws/infra"
SKIP_PARTS = {".terraform", ".venv", "node_modules", "cdk.out", "build"}

IAM_ATTACH_TYPES = {
    "aws_iam_role_policy_attachment": ("role",),
    "aws_iam_role_policy": ("role",),
    "aws_iam_policy_attachment": ("roles",),
    "aws_iam_role_policy_attachments_exclusive": ("role_name",),
    "aws_iam_role_policies_exclusive": ("role_name",),
}
SG_RULE_TYPES = ("aws_security_group_rule", "aws_vpc_security_group_ingress_rule",
                 "aws_vpc_security_group_egress_rule")
# Writes to EDH-owned objects that no PAI root may declare at all.
EDH_ONLY_TYPES = {
    "aws_vpc_ipv4_cidr_block_association", "aws_vpc_ipv6_cidr_block_association",
    "aws_vpc_peering_connection_accepter", "aws_vpc_peering_connection_options",
    "aws_default_security_group", "aws_default_route_table", "aws_default_network_acl", "aws_default_vpc",
    "aws_default_subnet", "aws_main_route_table_association", "aws_vpc_dhcp_options_association",
    "aws_budgets_budget_action", "aws_vpc_block_public_access_exclusion", "aws_vpc_block_public_access_options",
}
# aws_ec2_tag writes a tag onto an object that the root does not create. Only edh-on-aws/infra may use it, and only
# to give the capacity reservations of existing_capacity_reservation_ids (PAI-owned by contract) the two tags of a
# desktop reservation: for_each over that variable alone, resource_id = each.value, literal key and value.
DESKTOP_RESERVATION_TAGS = {"pai:protected": "true", "pai:capacity-use": "edh-desktops"}
EXISTING_RESERVATIONS = "var.existing_capacity_reservation_ids"
# Network objects that belong to the VPC they are created in: allowed only in a root that owns that VPC.
VPC_SCOPED = {
    "aws_subnet": "vpc_id", "aws_route_table": "vpc_id", "aws_internet_gateway": "vpc_id",
    "aws_egress_only_internet_gateway": "vpc_id", "aws_vpc_endpoint": "vpc_id", "aws_network_acl": "vpc_id",
    "aws_nat_gateway": "subnet_id",
}
# Never in edh-on-aws/infra: PAI adds no internet path, endpoint or ACL to the EDH VPC.
EDH_INFRA_FORBIDDEN = {
    "aws_nat_gateway", "aws_internet_gateway", "aws_internet_gateway_attachment", "aws_egress_only_internet_gateway",
    "aws_vpc_endpoint", "aws_vpc_endpoint_route_table_association", "aws_vpc_endpoint_subnet_association",
    "aws_vpc_endpoint_security_group_association", "aws_vpc_endpoint_policy", "aws_network_acl",
    "aws_network_acl_rule", "aws_network_acl_association", "aws_eip",
}
EDH_IDENTITY_TAG = re.compile(r'"edh:(?:ClusterId|JobOwner|JobProject|NodeType)"\s*=(?!=)')


# ------------------------------------------------------------------------------------------ HCL scanner

@dataclass
class Block:
    kind: str                      # resource, data, module, provisioner, import, ...
    labels: list[str]
    body: str                      # original text between the braces
    masked: str                    # same length; strings, heredocs and comments blanked
    attrs: dict = field(default_factory=dict)       # top-level attribute name -> original expression text
    children: list = field(default_factory=list)    # nested blocks


def _scan_template(text: str, i: int) -> int:
    """i points after '${' or '%{'; return the index after the matching '}'."""
    depth = 1
    while i < len(text):
        c = text[i]
        if c == '"':
            i = _scan_string(text, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return i


def _scan_string(text: str, i: int) -> int:
    """i points at an opening quote; return the index after the closing quote (template sequences included)."""
    i += 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c in "$%" and text[i + 1:i + 2] == "{" and text[i - 1:i] != c:
            i = _scan_template(text, i + 2)
            continue
        if c == '"':
            return i + 1
        i += 1
    return i


_HEREDOC = re.compile(r"<<-?([A-Za-z_][A-Za-z0-9_]*)[ \t]*\n")


def mask(text: str) -> str:
    """Blank out string contents, heredoc bodies and comments, keeping length, quotes and newlines."""
    out = list(text)
    i, n = 0, len(text)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if c == "#" or text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c == '"':
            j = _scan_string(text, i)
            blank(i + 1, max(i + 1, j - 1))
            i = j
        elif c == "<" and _HEREDOC.match(text, i):
            m = _HEREDOC.match(text, i)
            end = re.compile(r"^[ \t]*" + re.escape(m.group(1)) + r"[ \t]*$", re.M).search(text, m.end())
            j = end.end() if end else n
            blank(m.end(), end.start() if end else n)
            i = j
        else:
            i += 1
    return "".join(out)


_BLOCK_START = re.compile(r'^[ \t]*([A-Za-z_][A-Za-z0-9_-]*)((?:[ \t]+"[^"\n]*")*)[ \t]*\{', re.M)
_ATTR_START = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_-]*)[ \t]*=(?!=)", re.M)


def _matching_brace(masked: str, i: int) -> int:
    depth = 0
    for k in range(i, len(masked)):
        if masked[k] in "{[(":
            depth += 1
        elif masked[k] in "}])":
            depth -= 1
            if depth == 0:
                return k
    raise ValueError("unbalanced braces")


def parse_blocks(text: str, masked: str | None = None, base: int = 0) -> list[Block]:
    """Blocks at depth 0 of text, each with its top-level attributes and nested blocks."""
    masked = mask(text) if masked is None else masked
    blocks, i = [], 0
    while i < len(masked):
        m = _BLOCK_START.search(masked, i)
        if not m:
            break
        # Only blocks that start at depth 0 of this text.
        if _depth(masked, m.start()) != 0:
            i = m.end()
            continue
        open_at = m.end() - 1
        close_at = _matching_brace(masked, open_at)
        labels = re.findall(r'"([^"\n]*)"', text[m.start(2):m.end(2)]) if m.group(2) else []
        body, body_masked = text[open_at + 1:close_at], masked[open_at + 1:close_at]
        block = Block(m.group(1), labels, body, body_masked)
        block.attrs = top_level_attrs(body, body_masked)
        block.children = parse_blocks(body, body_masked)
        blocks.append(block)
        i = close_at + 1
    return blocks


def _depth(masked: str, pos: int) -> int:
    depth = 0
    for c in masked[:pos]:
        if c in "{[(":
            depth += 1
        elif c in "}])":
            depth -= 1
    return depth


def top_level_attrs(body: str, masked: str) -> dict:
    attrs = {}
    for m in _ATTR_START.finditer(masked):
        if _depth(masked, m.start()) != 0:
            continue
        start = m.end()
        depth, k = 0, start
        while k < len(masked):
            c = masked[k]
            if c in "{[(":
                depth += 1
            elif c in "}])":
                depth -= 1
            elif c == "\n" and depth == 0:
                break
            k += 1
        attrs[m.group(1)] = body[start:k].strip()
    return attrs


# --------------------------------------------------------------------------------------------- rules

@dataclass
class Unit:
    rel: str                       # directory relative to the repository
    blocks: list[Block]
    files: dict                    # file name -> text

    def declared(self, kind: str) -> set:
        return {f"{b.labels[0]}.{b.labels[1]}" for b in self.blocks if b.kind == kind and len(b.labels) == 2}

    def modules(self) -> set:
        return {b.labels[0] for b in self.blocks if b.kind == "module" and b.labels}


def _refs(expr: str) -> list[str]:
    """Resource-like references in an expression: aws_x.name, data.aws_x.name, module.name, var.x, local.x."""
    return re.findall(r"\b((?:data\.)?[a-z][a-z0-9_]*\.[A-Za-z_][A-Za-z0-9_-]*|var\.[A-Za-z_][A-Za-z0-9_]*"
                      r"|local\.[A-Za-z_][A-Za-z0-9_]*|module\.[A-Za-z_][A-Za-z0-9_-]*)", expr)


def _owned(expr: str, unit: Unit, types: tuple[str, ...], block: Block | None = None) -> bool:
    """True when every reference in expr points at a resource of one of types, or a module, of this unit.

    An expression that refers only to each.* or count.* is as good as the block's for_each or count, which must
    then itself refer to such a resource (for_each over EDH's subnet ids is not ownership).
    """
    if not expr:
        return False
    refs = _refs(expr)
    if not refs:
        return False  # a literal names something this root does not own
    declared = unit.declared("resource") & {r for r in refs if any(r.startswith(t + ".") for t in types)}
    meta = [r for r in refs if r.startswith(("each.", "count."))]
    for r in refs:
        if r in meta:
            continue
        if r.startswith("module.") and r.split(".", 1)[1] in unit.modules():
            continue
        if r in declared:
            continue
        return False
    if meta and len(meta) == len(refs):
        source = (block.attrs.get("for_each") or block.attrs.get("count")) if block is not None else None
        return bool(source) and _owned(source, unit, types)
    return True


def _literal(expr: str) -> str | None:
    """The value of a plain string literal (no template sequence), else None."""
    m = re.fullmatch(r'"([^"\\$%]*)"', expr.strip())
    return m.group(1) if m else None


def desktop_reservation_tag(b: Block) -> bool:
    """True for an aws_ec2_tag that puts one desktop-reservation tag on the reservations the PAI administrator lists."""
    key, value = _literal(b.attrs.get("key", "")), _literal(b.attrs.get("value", ""))
    return (_refs(b.attrs.get("for_each", "")) == [EXISTING_RESERVATIONS] and "count" not in b.attrs
            and b.attrs.get("resource_id", "").strip() == "each.value"
            and key in DESKTOP_RESERVATION_TAGS and value == DESKTOP_RESERVATION_TAGS[key])


def check_unit(unit: Unit) -> list[str]:
    """Violations of the ownership boundary in one Terraform root (directory)."""
    if unit.rel == OPERATOR_ROOT:
        return []
    found = []
    is_edh_infra = unit.rel == EDH_INFRA_ROOT
    resources = [b for b in unit.blocks if b.kind == "resource" and len(b.labels) == 2]
    for b in resources:
        rtype, name = b.labels
        addr = f"{rtype}.{name}"
        if rtype in EDH_ONLY_TYPES:
            found.append(f"{unit.rel}: {addr} writes an EDH-owned object (only edh-on-aws/operator may)")
        if rtype == "aws_ec2_tag" and not (is_edh_infra and desktop_reservation_tag(b)):
            found.append(f"{unit.rel}: {addr} tags an object this root does not create; only edh-on-aws/infra may, and "
                         "only with pai:protected=true or pai:capacity-use=edh-desktops on the reservations of "
                         "existing_capacity_reservation_ids")
        if rtype in IAM_ATTACH_TYPES:
            for key in IAM_ATTACH_TYPES[rtype]:
                expr = b.attrs.get(key, "")
                if key == "roles":
                    inner = expr.strip().lstrip("[").rstrip("]")
                    items = [x.strip() for x in inner.split(",") if x.strip()] or [""]
                    ok = all(_owned(x, unit, ("aws_iam_role",), b) for x in items)
                else:
                    ok = _owned(expr, unit, ("aws_iam_role",), b)
                if not ok:
                    found.append(f"{unit.rel}: {addr} attaches a policy to a role this root does not create "
                                 f"({key} = {expr or 'missing'}); EDH's roles get policies only from the operator")
        if rtype in SG_RULE_TYPES and not _owned(b.attrs.get("security_group_id", ""), unit, ("aws_security_group",), b):
            found.append(f"{unit.rel}: {addr} adds a rule to a security group this root does not create "
                         f"(security_group_id = {b.attrs.get('security_group_id') or 'missing'})")
        if rtype == "aws_ec2_managed_prefix_list_entry" and not _owned(
                b.attrs.get("prefix_list_id", ""), unit, ("aws_ec2_managed_prefix_list",), b):
            found.append(f"{unit.rel}: {addr} adds an entry to a prefix list this root does not create")
        if rtype == "aws_vpc_peering_connection":
            if re.search(r"^\s*true\s*$", b.attrs.get("auto_accept", "")):
                found.append(f"{unit.rel}: {addr} sets auto_accept = true (it would accept into the other VPC)")
            if any(c.kind == "accepter" for c in b.children):
                found.append(f"{unit.rel}: {addr} sets options on the accepter side")
        if rtype == "aws_ssm_parameter" and re.match(r'^"/edh/', b.attrs.get("name", "")):
            found.append(f"{unit.rel}: {addr} writes under /edh/, which belongs to EDH")
        if is_edh_infra:
            if rtype in EDH_INFRA_FORBIDDEN:
                found.append(f"{unit.rel}: {addr} would add an internet path, endpoint or ACL to the EDH VPC")
            if rtype == "aws_subnet" and not re.match(r"^false\b", b.attrs.get("map_public_ip_on_launch", "")):
                found.append(f"{unit.rel}: {addr} must set map_public_ip_on_launch = false (PAI subnets are private)")
            if rtype == "aws_route_table" and any(c.kind == "route" for c in b.children):
                found.append(f"{unit.rel}: {addr} declares in-line routes; use aws_route on PAI tables only")
            if rtype == "aws_route":
                if any(k in b.attrs for k in ("gateway_id", "egress_only_gateway_id", "carrier_gateway_id")):
                    found.append(f"{unit.rel}: {addr} routes to an internet gateway; PAI subnets use EDH's NAT path")
                if not _owned(b.attrs.get("route_table_id", ""), unit, ("aws_route_table",), b):
                    found.append(f"{unit.rel}: {addr} changes a route table this root does not create")
            if rtype == "aws_route_table_association" and not (
                    _owned(b.attrs.get("subnet_id", ""), unit, ("aws_subnet",), b) and
                    _owned(b.attrs.get("route_table_id", ""), unit, ("aws_route_table",), b)):
                found.append(f"{unit.rel}: {addr} associates a subnet or route table this root does not create")
        elif rtype in VPC_SCOPED:
            key = VPC_SCOPED[rtype]
            owner_types = ("aws_vpc",) if key == "vpc_id" else ("aws_subnet",)
            if not _owned(b.attrs.get(key, ""), unit, owner_types, b):
                found.append(f"{unit.rel}: {addr} is created in a VPC this root does not own ({key} = "
                             f"{b.attrs.get(key) or 'missing'})")
        elif rtype == "aws_route" and not _owned(b.attrs.get("route_table_id", ""), unit, ("aws_route_table",), b):
            found.append(f"{unit.rel}: {addr} changes a route table this root does not create")
        elif rtype == "aws_route_table_association" and not (
                _owned(b.attrs.get("subnet_id", b.attrs.get("gateway_id", "")), unit, ("aws_subnet",), b) and
                _owned(b.attrs.get("route_table_id", ""), unit, ("aws_route_table",), b)):
            found.append(f"{unit.rel}: {addr} associates a subnet or route table this root does not create")
    for fname, text in unit.files.items():
        masked = mask(text)
        for m in EDH_IDENTITY_TAG.finditer(text):
            if masked[m.start()] == '"':  # a real key, not text inside a comment or a longer string
                found.append(f"{unit.rel}/{fname}: sets EDH's own tag {m.group(0).split('=')[0].strip()}")
        if not is_edh_infra and re.search(r'"/edh/', text):
            found.append(f"{unit.rel}/{fname}: refers to /edh/ in SSM; only edh-on-aws/infra reads EDH's tree")
    if is_edh_infra:
        for b in unit.blocks:
            if b.kind == "import":
                found.append(f"{unit.rel}: an import block could adopt an EDH object into PAI's state")
            if b.kind == "data" and b.labels and b.labels[0] == "external":
                found.append(f"{unit.rel}: data \"external\" runs a program that could write anything")
            for child in b.children:
                if child.kind == "provisioner":
                    found.append(f"{unit.rel}: {'.'.join(b.labels)} runs a provisioner ({' '.join(child.labels)})")
    return found


def load_unit(directory: Path) -> Unit:
    files = {p.name: p.read_text(encoding="utf-8") for p in sorted(directory.glob("*.tf"))}
    blocks = []
    for text in files.values():
        blocks += parse_blocks(text)
    return Unit(directory.relative_to(REPO).as_posix() if directory.is_relative_to(REPO) else str(directory),
                blocks, files)


def terraform_dirs() -> list[Path]:
    dirs = set()
    for path in REPO.rglob("*.tf"):
        rel = path.relative_to(REPO)
        if any(part in SKIP_PARTS for part in rel.parts) or rel.parts[0] == "tests":
            continue
        dirs.add(path.parent)
    return sorted(dirs)


# --------------------------------------------------------------------------------------- repository test

def test_the_repository_has_the_edh_roots():
    rels = {d.relative_to(REPO).as_posix() for d in terraform_dirs()}
    assert EDH_INFRA_ROOT in rels and OPERATOR_ROOT in rels


def test_no_pai_root_writes_edh_owned_resources():
    violations = []
    for directory in terraform_dirs():
        violations += check_unit(load_unit(directory))
    assert not violations, "ownership boundary violations:\n" + "\n".join(violations)


def test_the_operator_root_is_the_only_writer_of_edh_side_steps():
    unit = load_unit(REPO / OPERATOR_ROOT)
    types = {b.labels[0] for b in unit.blocks if b.kind == "resource"}
    assert {"aws_vpc_ipv4_cidr_block_association", "aws_iam_role_policy_attachment",
            "aws_ec2_managed_prefix_list_entry"} <= types
    # It creates no PAI workload and nothing beyond the bundle's steps.
    assert types <= {"aws_vpc_ipv4_cidr_block_association", "aws_iam_role_policy_attachment",
                     "aws_ec2_managed_prefix_list_entry", "terraform_data"}, types


def test_edh_infra_creates_its_guardrail_unattached():
    unit = load_unit(REPO / EDH_INFRA_ROOT)
    policies = [b for b in unit.blocks if b.kind == "resource" and b.labels[0] == "aws_iam_policy"]
    assert any(b.labels[1] == "guardrail" for b in policies)
    # The only attachments in this root are inline policies of roles this root creates (each catalog job role, and
    # the opt-in Cosmos weights build); every policy meant for EDH's roles stays unattached (the one-time setup
    # attaches it).
    attachments = [b for b in unit.blocks if b.kind == "resource" and b.labels[0] in IAM_ATTACH_TYPES]
    assert sorted(b.labels for b in attachments) == [["aws_iam_role_policy", "catalog_job"],
                                                      ["aws_iam_role_policy", "cosmos3_weights"]]
    for attachment in attachments:
        assert _owned(attachment.attrs.get("role", ""), unit, ("aws_iam_role",), attachment)


def test_edh_infra_creates_every_policy_for_edh_roles_and_users_unattached():
    """The policies the one-time setup attaches (EDH's roles: guardrail, Batch submit, desktop ECR and desktop software
    reads, run records; people: the desktop user and image policies) exist and nothing in PAI attaches them."""
    unit = load_unit(REPO / EDH_INFRA_ROOT)
    names = {b.labels[1] for b in unit.blocks if b.kind == "resource" and b.labels[0] == "aws_iam_policy"}
    assert {"guardrail", "batch_front_door_submit", "desktop_ecr_read", "desktop_software_read", "desktop_user",
            "desktop_image", "runs_read"} <= names
    text = "\n".join(mask(t) for t in unit.files.values())
    for name in names:
        refs = re.findall(r"aws_iam_policy\." + re.escape(name) + r"\b", text)
        attached = [b for b in unit.blocks if b.kind == "resource" and b.labels[0] in IAM_ATTACH_TYPES
                    and re.search(r"aws_iam_policy\." + re.escape(name) + r"\b", b.body)]
        assert not attached, f"aws_iam_policy.{name} is attached by edh-on-aws/infra"
        assert refs is not None
    # Every PAI policy name starts with pai-, which the operator root and the one-time setup's deny (OP-A3) expect.
    files = "\n".join(unit.files.values())
    for local in ("dsw_user_policy_name", "dsw_read_policy_name_base", "dsw_image_policy_name"):
        found = re.search(local + r'\s*=\s*"\$\{local\.dsw_policy_prefix\}-', files)
        assert found, local
    assert re.search(r'dsw_policy_prefix\s*=\s*"pai-', files)


def test_the_desktop_documents_stay_private_and_are_never_sent_with_aws_documents():
    unit = load_unit(REPO / EDH_INFRA_ROOT)
    documents = [b for b in unit.blocks if b.kind == "resource" and b.labels[0] == "aws_ssm_document"]
    assert {b.labels[1] for b in documents} == {"desktop", "desktop_library"}
    for b in documents:
        assert "permissions" not in b.attrs and not any(c.kind == "permissions" for c in b.children), \
            f"aws_ssm_document.{b.labels[1]} shares a document"
        assert b.attrs.get("document_type", "").strip() == '"Command"'
    iam = unit.files["desktop_software_iam.tf"]
    assert '"NoOtherDocuments"' in iam and "AWS-RunShellScript" not in mask(iam)


def test_the_eks_front_door_gives_edh_no_access_policy_and_no_cluster_role():
    module = load_unit(REPO / "edh-on-aws" / "modules" / "eks-front-door")
    types = {b.labels[0] for b in module.blocks if b.kind == "resource"}
    assert "aws_eks_access_entry" in types and "aws_eks_access_policy_association" not in types
    assert not types & {"kubernetes_cluster_role_v1", "kubernetes_cluster_role_binding_v1", "kubernetes_cluster_role",
                        "kubernetes_cluster_role_binding"}
    entry = next(b for b in module.blocks if b.kind == "resource" and b.labels == ["aws_eks_access_entry",
                                                                                  "edh_controller"])
    assert entry.attrs.get("kubernetes_groups", "").strip() == "[local.submitter_group]"
    assert entry.attrs.get("type", "").strip() == '"STANDARD"'
    roles = [b for b in module.blocks if b.kind == "resource" and b.labels[0] == "kubernetes_role_v1"]
    assert {b.labels[1] for b in roles} == {"submitter", "viewer"}
    for role in roles:
        for rule in (c for c in role.children if c.kind == "rule"):
            resources, verbs = rule.attrs.get("resources", ""), rule.attrs.get("verbs", "")
            assert "secrets" not in resources and '"*"' not in resources and '"*"' not in verbs, role.labels
            assert set(re.findall(r'"([a-z]+)"', verbs)) <= {"create", "delete", "get", "list", "watch"}, role.labels
    submitter = next(r for r in roles if r.labels[1] == "submitter")
    verbs = sorted(re.findall(r'"([a-z]+)"', " ".join(c.attrs.get("verbs", "") for c in submitter.children)))
    assert verbs == ["create", "delete", "get", "list", "list"], verbs  # jobs: create get list delete; pods: list
    assert "kyverno" not in "\n".join(mask(t) for t in module.files.values()).lower()
    for root in ("edh-on-aws/eks", "edh-on-aws/modules/eks-front-door", "edh-on-aws/modules/catalog-iam"):
        unit = load_unit(REPO / root)
        assert not any(re.search(r'"/edh/', t) for t in unit.files.values()), f"{root} reads EDH's /edh/ tree"


def test_the_pai_components_publish_only_their_own_scheduling_parameters():
    for rel, component in (("isaac-lab-on-aws/infra", "isaac-lab"), ("isaac-gr00t-on-aws/infra", "gr00t")):
        unit = load_unit(REPO / rel)
        params = [b for b in unit.blocks if b.kind == "resource" and b.labels == ["aws_ssm_parameter",
                                                                                 "scheduling_batch"]]
        assert len(params) == 1, rel
        assert params[0].attrs.get("name", "").strip() == f'"/${{var.project_name}}/scheduling/batch/{component}"'
    cosmos = load_unit(REPO / "cosmos-on-aws" / "infra")
    for b in cosmos.blocks:
        if b.kind == "resource" and b.labels[0] == "aws_ssm_parameter":
            assert not b.attrs.get("name", "").strip().startswith('"/edh/'), b.labels


def test_edh_infra_tags_only_the_listed_reservations_and_never_one_edh_created():
    unit = load_unit(REPO / EDH_INFRA_ROOT)
    tags = [b for b in unit.blocks if b.kind == "resource" and b.labels[0] == "aws_ec2_tag"]
    # Exactly the two tags of a desktop reservation, each on the listed reservations only.
    assert {(_literal(b.attrs["key"]), _literal(b.attrs["value"])) for b in tags} == set(DESKTOP_RESERVATION_TAGS.items())
    assert all(desktop_reservation_tag(b) for b in tags)
    # No tag is written before the plan has checked the reservations: the holder refuses EDH's own reservations
    # (EDH tags each one it creates with edh: keys) and reservations designated for another use.
    holder = [b for b in unit.blocks if b.kind == "resource" and b.labels == ["terraform_data", "existing_capacity_reservations"]]
    assert len(holder) == 1
    assert all("terraform_data.existing_capacity_reservations" in b.attrs.get("depends_on", "") for b in tags)
    lifecycle = next(c for c in holder[0].children if c.kind == "lifecycle")
    conditions = " ".join(p.attrs.get("condition", "") for p in lifecycle.children if p.kind == "precondition")
    assert "local.existing_reservations_created_by_edh" in conditions
    assert "local.existing_reservations_for_other_use" in conditions
    definitions = {k: v for b in unit.blocks if b.kind == "locals" for k, v in b.attrs.items()}
    assert 'startswith(k, "edh:")' in definitions["existing_reservations_created_by_edh"]


def test_edh_infra_creates_only_targeted_reservations_tagged_for_desktops():
    unit = load_unit(REPO / EDH_INFRA_ROOT)
    created = [b for b in unit.blocks if b.kind == "resource" and b.labels[0] == "aws_ec2_capacity_reservation"]
    assert created, "edh-on-aws/infra creates the reservations of capacity_reservations"
    for b in created:
        # targeted: an open reservation would be consumed by any matching launch in the account
        assert _literal(b.attrs.get("instance_match_criteria", "")) == "targeted"
        assert "local.desktop_reservation_tags" in b.attrs.get("tags", "")
    definitions = {k: v for b in unit.blocks if b.kind == "locals" for k, v in b.attrs.items()}
    assert dict(re.findall(r'"([a-z:-]+)"\s*=\s*"([a-z-]+)"', definitions["desktop_reservation_tags"])) == \
        DESKTOP_RESERVATION_TAGS
    # The guardrail's launch denial for pai:protected reservations exempts exactly that tag.
    guardrail = definitions["guardrail_policy"]
    assert re.search(r'Sid\s*=\s*"DenyLaunchIntoPaiReservations"', guardrail)
    assert re.search(r'StringNotEquals\s*=\s*\{\s*"aws:ResourceTag/pai:capacity-use"\s*=\s*"edh-desktops"\s*\}',
                     guardrail)


def test_only_edh_infra_opens_reservations_to_edh():
    # The desktop tag lets EDH's roles launch into a pai:protected reservation; no other PAI root may set it.
    for directory in terraform_dirs():
        unit = load_unit(directory)
        if unit.rel == EDH_INFRA_ROOT:
            continue
        hits = [name for name, text in unit.files.items() if "edh-desktops" in text]
        assert not hits, f"{unit.rel}: {hits} name the desktop reservation tag pai:capacity-use=edh-desktops"


# ------------------------------------------------------------------------- the checker, both directions

def _unit(rel: str, text: str) -> Unit:
    return Unit(rel, parse_blocks(text), {"main.tf": text})


def test_scanner_handles_strings_heredocs_and_comments():
    text = '''
    # resource "aws_ec2_tag" "commented" {}
    resource "aws_iam_policy" "p" {
      name   = "x-${jsonencode({a = "}"})}"
      policy = <<-EOT
        { "Statement": [ { "Effect": "Deny" } ] }
        resource "aws_ec2_tag" "in_heredoc" {}
      EOT
      tags = { "a" = "{" }
    }
    '''
    blocks = parse_blocks(text)
    assert [(b.kind, b.labels) for b in blocks] == [("resource", ["aws_iam_policy", "p"])]
    assert blocks[0].attrs["name"].startswith('"x-')
    assert set(blocks[0].attrs) == {"name", "policy", "tags"}


@pytest.mark.parametrize("rel, text", [
    ("foundation/infra", 'resource "aws_iam_role_policy_attachment" "x" {\n  role = data.aws_iam_role.edh.name\n  policy_arn = "arn"\n}\n'),
    ("foundation/infra", 'resource "aws_iam_role_policy_attachment" "x" {\n  role = var.controller_role\n  policy_arn = "arn"\n}\n'),
    ("foundation/infra", 'resource "aws_iam_role_policy" "x" {\n  role = "edh-test1-ControllerRole"\n  policy = "{}"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_iam_role_policy_attachment" "x" {\n  role = local.edh_controller_role_name\n  policy_arn = aws_iam_policy.guardrail["a"].arn\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_iam_policy_attachment" "x" {\n  name = "x"\n  roles = [local.edh_controller_role_name]\n  policy_arn = "arn"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_vpc_ipv4_cidr_block_association" "x" {\n  vpc_id = local.edh_vpc_id\n  cidr_block = "10.30.0.0/16"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ec2_managed_prefix_list_entry" "x" {\n  prefix_list_id = local.clients\n  cidr = "203.0.113.0/24"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_vpc_security_group_ingress_rule" "x" {\n  security_group_id = local.edh_vdi_sg_id\n  cidr_ipv4 = "10.30.0.0/16"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_route" "x" {\n  route_table_id = data.aws_route_table.edh_private["rtb"].id\n  destination_cidr_block = "10.30.0.0/16"\n  nat_gateway_id = "nat"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_route_table" "pai" {\n  vpc_id = local.edh_vpc_id\n}\nresource "aws_route" "x" {\n  route_table_id = aws_route_table.pai.id\n  destination_cidr_block = "0.0.0.0/0"\n  gateway_id = "igw-1"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_subnet" "pai" {\n  vpc_id = local.edh_vpc_id\n  cidr_block = "10.30.0.0/20"\n  map_public_ip_on_launch = true\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_route_table" "pai" {\n  vpc_id = local.edh_vpc_id\n}\nresource "aws_route_table_association" "x" {\n  for_each = toset(local.edh_private_subnet_ids)\n  subnet_id = each.value\n  route_table_id = aws_route_table.pai.id\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_nat_gateway" "x" {\n  subnet_id = aws_subnet.pai.id\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_vpc_endpoint" "s3" {\n  vpc_id = local.edh_vpc_id\n  service_name = "s3"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_vpc_peering_connection" "x" {\n  vpc_id = "a"\n  peer_vpc_id = "b"\n  auto_accept = true\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ssm_parameter" "x" {\n  name = "/edh/${var.edh_cluster_id}/configuration/x"\n  type = "String"\n  value = "v"\n}\n'),
    ("edh-on-aws/infra", 'resource "terraform_data" "x" {\n  provisioner "local-exec" {\n    command = "aws ec2 associate-vpc-cidr-block"\n  }\n}\n'),
    ("edh-on-aws/infra", 'import {\n  to = aws_iam_role.edh\n  id = "edh-test1-ControllerRole"\n}\n'),
    ("edh-on-aws/infra", 'data "external" "x" {\n  program = ["aws"]\n}\n'),
    ("isaac-lab-on-aws/infra", 'resource "aws_batch_job_queue" "q" {\n  name = "q"\n  tags = {\n    "edh:JobOwner" = "alice"\n  }\n}\n'),
    ("isaac-lab-on-aws/infra", 'data "aws_ssm_parameter" "x" {\n  name = "/edh/edh-test1/configuration/VpcId"\n}\n'),
    ("isaac-lab-on-aws/infra", 'resource "aws_subnet" "x" {\n  vpc_id = data.aws_ssm_parameter.vpc.value\n  cidr_block = "10.1.9.0/24"\n}\n'),
    ("isaac-lab-on-aws/infra", 'resource "aws_vpc_block_public_access_exclusion" "x" {\n  subnet_id = "subnet-1"\n  internet_gateway_exclusion_mode = "allow-bidirectional"\n}\n'),
    # Tags: only the two desktop tags, only on the reservations the PAI administrator lists, only in edh-on-aws/infra.
    ("edh-on-aws/infra", 'resource "aws_ec2_tag" "x" {\n  for_each = toset(local.edh_private_subnet_ids)\n  resource_id = each.value\n  key = "pai:protected"\n  value = "true"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ec2_tag" "x" {\n  for_each = toset(concat(var.existing_capacity_reservation_ids, local.edh_private_subnet_ids))\n  resource_id = each.value\n  key = "pai:protected"\n  value = "true"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ec2_tag" "x" {\n  for_each = toset(var.existing_capacity_reservation_ids)\n  resource_id = each.value\n  key = "edh:ClusterId"\n  value = "edh-test1"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ec2_tag" "x" {\n  for_each = toset(var.existing_capacity_reservation_ids)\n  resource_id = each.value\n  key = "pai:capacity-use"\n  value = "training"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ec2_tag" "x" {\n  for_each = toset(var.existing_capacity_reservation_ids)\n  resource_id = each.value\n  key = each.key\n  value = "true"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ec2_tag" "x" {\n  resource_id = "cr-0aaa001"\n  key = "pai:protected"\n  value = "true"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ec2_tag" "x" {\n  for_each = toset(var.existing_capacity_reservation_ids)\n  resource_id = local.edh_vpc_id\n  key = "pai:protected"\n  value = "true"\n}\n'),
    ("foundation/infra", 'resource "aws_ec2_tag" "x" {\n  for_each = toset(var.existing_capacity_reservation_ids)\n  resource_id = each.value\n  key = "pai:protected"\n  value = "true"\n}\n'),
])
def test_refused(rel, text):
    assert check_unit(_unit(rel, text)), f"expected a violation for:\n{text}"


@pytest.mark.parametrize("rel, text", [
    ("foundation/infra", 'resource "aws_iam_role" "r" {\n  name = "r"\n  assume_role_policy = "{}"\n}\nresource "aws_iam_role_policy_attachment" "x" {\n  role = aws_iam_role.r.name\n  policy_arn = "arn"\n}\n'),
    ("foundation/infra", 'resource "aws_vpc" "main" {\n  cidr_block = "10.1.0.0/16"\n}\nresource "aws_subnet" "s" {\n  vpc_id = aws_vpc.main.id\n  cidr_block = "10.1.1.0/24"\n}\nresource "aws_route_table" "rt" {\n  vpc_id = aws_vpc.main.id\n}\nresource "aws_route_table_association" "a" {\n  subnet_id = aws_subnet.s.id\n  route_table_id = aws_route_table.rt.id\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_security_group" "mine" {\n  vpc_id = local.edh_vpc_id\n}\nresource "aws_vpc_security_group_ingress_rule" "x" {\n  security_group_id = aws_security_group.mine.id\n  referenced_security_group_id = local.edh_vdi_sg_id\n  from_port = 443\n  to_port = 443\n  ip_protocol = "tcp"\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_subnet" "pai" {\n  for_each = local.plan\n  vpc_id = local.edh_vpc_id\n  cidr_block = each.value.cidr\n  map_public_ip_on_launch = false\n}\nresource "aws_route_table" "pai" {\n  for_each = local.plan\n  vpc_id = local.edh_vpc_id\n}\nresource "aws_route" "d" {\n  for_each = local.plan\n  route_table_id = aws_route_table.pai[each.key].id\n  destination_cidr_block = "0.0.0.0/0"\n  nat_gateway_id = local.nat[each.key]\n}\nresource "aws_route_table_association" "a" {\n  for_each = local.plan\n  subnet_id = aws_subnet.pai[each.key].id\n  route_table_id = aws_route_table.pai[each.key].id\n}\n'),
    ("edh-on-aws/infra", 'data "aws_ssm_parameters_by_path" "edh" {\n  path = "/edh/${var.edh_cluster_id}/configuration"\n}\nresource "aws_ssm_parameter" "x" {\n  name = "/physical-ai/edh/cluster-id"\n  type = "String"\n  value = var.edh_cluster_id\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_iam_policy" "p" {\n  name = "p"\n  policy = jsonencode({ Condition = { StringEquals = { "aws:RequestTag/edh:ClusterId" = var.edh_cluster_id } } })\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_vpc_peering_connection" "x" {\n  vpc_id = "a"\n  peer_vpc_id = "b"\n  auto_accept = false\n}\n'),
    ("edh-on-aws/operator", 'resource "aws_vpc_ipv4_cidr_block_association" "pai" {\n  vpc_id = var.edh_vpc_id\n  cidr_block = var.pai_secondary_cidr\n}\nresource "aws_iam_role_policy_attachment" "pai" {\n  role = var.role\n  policy_arn = var.arn\n}\n'),
    ("edh-on-aws/infra", 'resource "aws_ec2_tag" "p" {\n  for_each = toset(var.existing_capacity_reservation_ids)\n  resource_id = each.value\n  key = "pai:protected"\n  value = "true"\n}\nresource "aws_ec2_tag" "u" {\n  for_each = toset(var.existing_capacity_reservation_ids)\n  resource_id = each.value\n  key = "pai:capacity-use"\n  value = "edh-desktops"\n}\n'),
])
def test_allowed(rel, text):
    assert check_unit(_unit(rel, text)) == []
