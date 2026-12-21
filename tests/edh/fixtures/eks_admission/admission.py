"""Admission of EDH's EKS Jobs through the front door's policies, offline (test helper).

``edh_job_manifest`` builds the Job exactly as EDH 26.11.0 does for a portal or API submit
(``source/soca/cluster_manager/web_interface/api/v1/containers/eks/job.py``, the POST handler, lines 473-640).
``admit`` then runs what the API server runs for a CREATE in the job namespace: the decoded object (empty lists and
maps omitted, quantities in canonical form), the mutating policy's match conditions and JSON patch, the decoded
result, and the validating policy's checks in order. When EDH changes its manifest in a release, update
``edh_job_manifest`` from that release's ``job.py`` and run the policy tests before upgrading EDH.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any

from cel_eval import CelError, Evaluator, apply_json_patch, canonical_quantity

EDH_RELEASE = "26.11.0"


class EdhRefused(Exception):
    """EDH itself refuses the form before anything reaches Kubernetes."""


def edh_job_manifest(form: dict, user: str, cluster_id: str) -> dict:
    """The batch/v1 Job that EDH 26.11.0 submits for a launch form (same defaults, parsing and refusals)."""
    image_uri = form.get("image_uri") or ""
    job_name = form.get("job_name") or ""
    cpu = form.get("cpu") or "1"
    gpu = form.get("gpu") or "0"
    memory = form.get("memory") or "1"
    instance_type = form.get("instance_type") or ""
    if not image_uri or not form.get("eks_cluster") or not job_name:
        raise EdhRefused("missing parameter")

    def parsed(field: str, invalid_is_empty: bool) -> list:
        if form.get(field) is None:
            return []
        try:
            return json.loads(form[field])
        except json.JSONDecodeError:
            if invalid_is_empty:  # envVars: invalid JSON silently becomes no environment
                return []
            raise EdhRefused(f"unable to parse {field}")

    env = parsed("envVars", True)
    command = parsed("overrideCommands", False)
    args = parsed("overrideArgs", False)

    try:
        memory_str = f"{int(float(memory) * 1024)}Mi"
    except ValueError:
        raise EdhRefused(f"invalid memory value {memory}")
    try:
        cpu_input = float(cpu)
    except ValueError:
        raise EdhRefused(f"invalid cpu value {cpu}")
    cpu_str = f"{int(cpu_input * 1000)}m" if cpu_input < 1 else str(cpu_input)

    node_selector = {}
    if instance_type:
        node_selector["node.kubernetes.io/instance-type"] = instance_type
    try:
        int(gpu)
    except ValueError:
        raise EdhRefused(f"invalid gpu value {gpu}")
    if gpu != "0":
        node_selector["nvidia.com/gpu"] = gpu
    if not re.match(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*", job_name.lower()):
        raise EdhRefused(f"invalid job name {job_name}")

    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": job_name.lower(), "labels": {"edh_JobOwner": user, "edh_ClusterId": cluster_id}},
        "spec": {
            "ttlSecondsAfterFinished": 3600,
            "template": {
                "spec": {
                    "nodeSelector": node_selector,
                    "containers": [{
                        "name": "example",
                        "image": image_uri,
                        "command": command,
                        "args": args,
                        "resources": {"requests": {"cpu": cpu_str, "memory": memory_str},
                                      "limits": {"cpu": cpu_str, "memory": memory_str}},
                        "env": env,
                    }],
                    "restartPolicy": "Never",
                }
            },
            "backoffLimit": 4,
        },
    }


def _drop_empty(value: Any) -> Any:
    """Kubernetes omits empty optional lists, maps and strings when it serializes an object."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            v = _drop_empty(v)
            if v in ([], {}, "") and k != "creationTimestamp":
                continue
            out[k] = v
        return out
    if isinstance(value, list):
        return [_drop_empty(v) for v in value]
    return value


def decoded(job: dict) -> dict:
    """The Job as admission sees it after the API server decoded the request body."""
    out = _drop_empty(copy.deepcopy(job))
    template = out["spec"]["template"]
    template.setdefault("metadata", {"creationTimestamp": None})
    for c in template["spec"].get("containers", []):
        for kind in ("requests", "limits"):
            q = c.get("resources", {}).get(kind)
            if q:
                c["resources"][kind] = {k: canonical_quantity(v) for k, v in q.items()}
    for v in template["spec"].get("volumes", []):
        if "sizeLimit" in v.get("emptyDir", {}):
            v["emptyDir"]["sizeLimit"] = canonical_quantity(v["emptyDir"]["sizeLimit"])
    return out


@dataclass
class Result:
    allowed: bool
    message: str
    job: dict
    mutated: bool


def request_for(user: str, groups: list[str]) -> dict:
    return {"operation": "CREATE", "namespace": "edh-jobs", "userInfo": {"username": user, "groups": groups},
            "resource": {"group": "batch", "version": "v1", "resource": "jobs"}}


def mutate(policy: dict, job: dict, request: dict) -> tuple[dict, bool]:
    """Run the mutating policy: no change unless every match condition holds; errors refuse (failurePolicy Fail)."""
    spec = policy["spec"]
    for condition in spec.get("matchConditions", []):
        if Evaluator(job, request).evaluate(condition["expression"]) is not True:
            return job, False
    ev = Evaluator(job, request, spec.get("variables"))
    patches = []
    for mutation in spec["mutations"]:
        if mutation["patchType"] != "JSONPatch":
            raise AssertionError("only JSON patch mutations are evaluated offline")
        result = ev.evaluate(mutation["jsonPatch"]["expression"], mutation=True)
        if not isinstance(result, list):
            raise CelError("a JSON patch expression must return a list")
        patches += result
    return (apply_json_patch(job, patches), True) if patches else (job, False)


def validate(policy: dict, job: dict, request: dict) -> tuple[bool, str]:
    """Run the validating policy's checks in order; the first failure is the refusal and its message."""
    spec = policy["spec"]
    ev = Evaluator(job, request, spec.get("variables"))
    for check in spec["validations"]:
        if ev.evaluate(check["expression"]) is True:
            continue
        message = check.get("message", "")
        if "messageExpression" in check:
            try:
                computed = ev.evaluate(check["messageExpression"])
                if isinstance(computed, str) and computed:
                    message = computed
            except CelError:
                pass
        return False, message
    return True, ""


def admit(policies: dict, job: dict, user: str, groups: list[str]) -> Result:
    request = request_for(user, groups)
    incoming = decoded(job)
    try:
        changed, mutated = mutate(policies["mutating_policy"], incoming, request)
        final = decoded(changed)
        allowed, message = validate(policies["validating_policy"], final, request)
    except CelError as err:  # failurePolicy: Fail
        return Result(False, f"admission policy error: {err}", incoming, False)
    return Result(allowed, message, final, mutated)


def projection(job: dict) -> dict:
    """The fields the policies set or check, for comparing a result with its expectation."""
    pod = job["spec"]["template"]["spec"]
    c = pod["containers"][0]
    labels = job["spec"]["template"].get("metadata", {}).get("labels", {})
    return {
        "image": c.get("image"),
        "command": c.get("command"),
        "args": c.get("args"),
        "env": c.get("env"),
        "resources": c.get("resources"),
        "volumeMounts": c.get("volumeMounts"),
        "securityContext": c.get("securityContext"),
        "nodeSelector": pod.get("nodeSelector"),
        "tolerations": pod.get("tolerations"),
        "serviceAccountName": pod.get("serviceAccountName"),
        "automountServiceAccountToken": pod.get("automountServiceAccountToken"),
        "priorityClassName": pod.get("priorityClassName"),
        "volumes": pod.get("volumes"),
        "activeDeadlineSeconds": job["spec"].get("activeDeadlineSeconds"),
        "backoffLimit": job["spec"].get("backoffLimit"),
        "podFailurePolicy": job["spec"].get("podFailurePolicy"),
        "podReplacementPolicy": job["spec"].get("podReplacementPolicy"),
        "ttlSecondsAfterFinished": job["spec"].get("ttlSecondsAfterFinished"),
        "templateLabels": {k: v for k, v in sorted(labels.items()) if k.startswith(("edh_", "pai.edh/"))},
    }
