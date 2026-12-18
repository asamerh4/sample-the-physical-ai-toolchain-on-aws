"""Static properties of the EKS front door's Terraform that `terraform test` cannot express.

The module (edh-on-aws/modules/eks-front-door) and its root (edh-on-aws/eks) give EDH's controller role an EKS access
entry and namespace RBAC, nothing more. These checks read the .tf files and fail when a change would widen that:

* no EKS access policy association anywhere (no cluster admin, no namespace "edit"), no ClusterRole or
  ClusterRoleBinding, no Helm release (no third-party admission controller);
* every access entry is STANDARD and joins exactly one of the front door's two groups;
* the job role's policy statements name no wildcard resource and no delete, Secrets Manager or ECR action;
* the Kubernetes objects stay in the job namespace, except the priority class and the two admission policies.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DIRS = [REPO / "edh-on-aws" / "modules" / "eks-front-door", REPO / "edh-on-aws" / "modules" / "eks-front-door" / "job-shape",
        REPO / "edh-on-aws" / "eks"]
FILES = sorted(p for d in DIRS for p in d.glob("*.tf"))
CODE = {p: re.sub(r"(?m)#.*$", "", p.read_text(encoding="utf-8")) for p in FILES}  # comments removed
RESOURCE = re.compile(r'^resource\s+"([a-z0-9_]+)"\s+"([A-Za-z0-9_-]+)"', re.M)


def _resources() -> list[tuple[str, str, Path]]:
    return [(m.group(1), m.group(2), p) for p, text in CODE.items() for m in RESOURCE.finditer(text)]


def _block(text: str, start: int) -> str:
    depth, i = 0, text.index("{", start)
    for j in range(i, len(text)):
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return text[i:j + 1]
    raise AssertionError("unbalanced block")


def test_the_scan_finds_the_front_door():
    kinds = {r[0] for r in _resources()}
    assert {"aws_eks_access_entry", "kubernetes_role_v1", "kubernetes_manifest", "aws_iam_role",
            "aws_eks_pod_identity_association", "kubernetes_network_policy_v1"} <= kinds


@pytest.mark.parametrize("forbidden", [
    "aws_eks_access_policy_association", "kubernetes_cluster_role_v1", "kubernetes_cluster_role_binding_v1",
    "kubernetes_cluster_role", "kubernetes_cluster_role_binding", "helm_release", "kubernetes_secret_v1",
    "kubernetes_persistent_volume_claim_v1", "aws_iam_role_policy_attachment", "aws_iam_policy_attachment",
])
def test_no_resource_that_would_widen_edh_access(forbidden):
    hits = [f"{p.relative_to(REPO)}: {kind}.{name}" for kind, name, p in _resources() if kind == forbidden]
    assert not hits, hits


def test_access_entries_join_only_the_front_door_groups():
    entries = []
    for p, text in CODE.items():
        for m in re.finditer(r'resource\s+"aws_eks_access_entry"\s+"([^"]+)"', text):
            entries.append((m.group(1), _block(text, m.end())))
    assert {name for name, _ in entries} == {"edh_controller", "viewer"}
    for name, body in entries:
        assert re.search(r'type\s*=\s*"STANDARD"', body), name
        groups = re.search(r"kubernetes_groups\s*=\s*\[([^\]]*)\]", body).group(1).strip()
        assert groups in ("local.submitter_group", "local.viewer_group"), (name, groups)
    locals_text = CODE[REPO / "edh-on-aws" / "modules" / "eks-front-door" / "main.tf"]
    assert re.search(r'submitter_group\s*=\s*"pai-edh-submitters"', locals_text)
    assert re.search(r'viewer_group\s*=\s*"pai-edh-viewers"', locals_text)


def test_the_submitter_role_has_exactly_the_calls_edh_makes():
    text = CODE[REPO / "edh-on-aws" / "modules" / "eks-front-door" / "rbac.tf"]
    role = _block(text, text.index('resource "kubernetes_role_v1" "submitter"'))
    rules = re.findall(r"rule\s*\{([^}]*)\}", role)
    parsed = [{k: re.findall(r'"([^"]*)"', re.search(k + r"\s*=\s*\[([^\]]*)\]", r).group(1))
               for k in ("api_groups", "resources", "verbs")} for r in rules]
    assert parsed == [{"api_groups": ["batch"], "resources": ["jobs"], "verbs": ["create", "delete", "get", "list"]},
                      {"api_groups": [""], "resources": ["pods"], "verbs": ["list"]}]


def test_the_job_role_policy_has_no_wildcard_and_no_dangerous_action():
    text = CODE[REPO / "edh-on-aws" / "modules" / "eks-front-door" / "identity.tf"]
    statements = text[text.index("job_policy_statements"):text.index("job_policy = jsonencode")]
    actions = [a for block in re.findall(r"Action\s*=\s*\[([^\]]*)\]", statements) for a in re.findall(r'"([^"]+)"', block)]
    assert set(actions) == {"s3:GetObject", "s3:ListBucket", "s3:AbortMultipartUpload", "s3:PutObject",
                            "kms:Decrypt", "kms:GenerateDataKey"}
    assert not re.search(r'Resource\s*=\s*"\*"|Resource\s*=\s*\["\*"\]', statements)


def test_kubernetes_objects_stay_in_the_job_namespace():
    cluster_scoped = {"kubernetes_namespace_v1", "kubernetes_priority_class_v1", "kubernetes_manifest"}
    for kind, name, p in _resources():
        if not kind.startswith("kubernetes_") or kind in cluster_scoped:
            continue
        body = _block(CODE[p], CODE[p].index(f'resource "{kind}" "{name}"'))
        assert "namespace = kubernetes_namespace_v1.jobs.metadata[0].name" in re.sub(r"\s+", " ", body), f"{kind}.{name}"
