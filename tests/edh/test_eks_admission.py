"""The EKS front door's admission policies against EDH 26.11.0's Job manifests.

The mutating policy completes the Job that EDH sends (GPU limit, pool, tolerations, service account, shared
memory, deadline, retries, TTL, priority, environment); the validating policy refuses every Job that is not in the
completed shape. The policies are rendered by Terraform from fixtures/reference-inputs.json into
fixtures/rendered-policies.json (fixtures/render-golden.sh; the job-shape module's own test fails when that file is
stale). These tests evaluate the rendered CEL:

* offline, always: with the small CEL evaluator in fixtures/eks_admission (the subset the policies use), on every
  case of fixtures/edh-26.11.0-cases.json, whose expectations are written by hand;
* against a real API server, opt-in: set PAI_EDH_KUBE_ASSETS to a directory that holds kube-apiserver and etcd of
  Kubernetes 1.36 or later (for example an envtest release). The test starts both on 127.0.0.1 only, with TLS
  verified against a throwaway CA, and runs the same cases as server-side dry runs. Run it for every new EDH
  release before upgrading EDH.
"""

from __future__ import annotations

import copy
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "edh-on-aws" / "modules" / "eks-front-door" / "fixtures"
sys.path.insert(0, str(Path(__file__).parent / "fixtures" / "eks_admission"))

import admission  # noqa: E402
from cel_eval import (CelCompileError, CelError, CelUnsupported, Evaluator, Quantity, _Parser, apply_json_patch,  # noqa: E402
                      canonical_quantity)

POLICIES = json.loads((FIXTURES / "rendered-policies.json").read_text(encoding="utf-8"))
INPUTS = json.loads((FIXTURES / "reference-inputs.json").read_text(encoding="utf-8"))
CASES = json.loads((FIXTURES / "edh-26.11.0-cases.json").read_text(encoding="utf-8"))
REGISTRY = CASES["registry"]


def _fill(value):
    """Replace the {registry} placeholder of the case file."""
    if isinstance(value, str):
        return value.replace("{registry}", REGISTRY)
    if isinstance(value, list):
        return [_fill(v) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v) for k, v in value.items()}
    return value


def _case_job(case: dict) -> dict:
    form = {"eks_cluster": "physical-ai-dev-cosmos3", "namespace": INPUTS["namespace"], **_fill(case["form"])}
    return admission.edh_job_manifest(form, CASES["edh_user"], case.get("cluster_id", CASES["cluster_id"]))


def _caller(case: dict) -> dict:
    return case.get("caller", CASES["caller"])


def _check(case: dict, allowed: bool, message: str, job: dict, mutated: bool | None) -> None:
    expect = _fill(case["expect"])
    assert allowed is expect["allowed"], f"{case['name']}: allowed={allowed}, message={message!r}"
    if not expect["allowed"]:
        assert expect["message"] in message, f"{case['name']}: refusal {message!r} lacks {expect['message']!r}"
        if "mutated" in expect and mutated is not None:
            assert mutated is expect["mutated"]
        return
    got = admission.projection(job)
    for key, value in expect.get("fields", {}).items():
        assert got[key] == value, f"{case['name']}: {key} is {got[key]!r}, expected {value!r}"
    env = got["env"] or []
    if "env_names" in expect:
        assert [e["name"] for e in env] == expect["env_names"], case["name"]
    by_name = {e["name"]: e for e in env}
    for name, value in expect.get("env", {}).items():
        assert name in by_name, f"{case['name']}: no {name} in the environment"
        entry = {k: v for k, v in by_name[name].items() if k != "name"}
        assert entry == (value if isinstance(value, dict) else {"value": value}), f"{case['name']}: {name}"


# ------------------------------------------------------------------------------------------ offline cases

@pytest.mark.parametrize("case", CASES["cases"], ids=[c["name"] for c in CASES["cases"]])
def test_edh_job_through_the_policies(case):
    caller = _caller(case)
    result = admission.admit(POLICIES, _case_job(case), caller["user"], caller["groups"])
    _check(case, result.allowed, result.message, result.job, result.mutated)


def test_the_cases_cover_both_directions_and_every_gpu_count():
    allowed = [c for c in CASES["cases"] if c["expect"]["allowed"]]
    refused = [c for c in CASES["cases"] if not c["expect"]["allowed"]]
    assert len(allowed) >= 8 and len(refused) >= 15
    gpus = {c["form"].get("gpu", "0") for c in CASES["cases"]}
    assert {"0", "1", "4", "8"} <= gpus
    with_type = {c["form"].get("gpu") for c in allowed if c["form"].get("instance_type")}
    assert {"1", "4", "8"} <= with_type, "every GPU count is covered with and without an instance type"
    long_name = next(c for c in CASES["cases"] if c["name"] == "job-name-of-52-characters")
    assert len(long_name["form"]["job_name"]) == 52


def test_only_complete_jobs_pass_when_the_mutation_is_missing():
    """With the mutating policy absent (or broken), every EDH Job is refused: the guard fails closed."""
    without = {"mutating_policy": {"spec": {"matchConditions": [{"name": "never", "expression": "false"}],
                                            "mutations": []}},
               "validating_policy": POLICIES["validating_policy"]}
    for case in CASES["cases"]:
        caller = _caller(case)
        result = admission.admit(without, _case_job(case), caller["user"], caller["groups"])
        assert not result.allowed, case["name"]


def _completed_job() -> dict:
    case = CASES["cases"][0]
    caller = _caller(case)
    result = admission.admit(POLICIES, _case_job(case), caller["user"], caller["groups"])
    assert result.allowed and result.mutated
    return result.job


def _pod(job: dict) -> dict:
    return job["spec"]["template"]["spec"]


TAMPERING = {
    "toleration-of-every-taint": (lambda j: _pod(j)["tolerations"].append({"operator": "Exists"}),
                                  "Only the tolerations of the EDH node pool"),
    "toleration-of-another-taint": (lambda j: _pod(j)["tolerations"].append({"key": "node.kubernetes.io/purpose",
                                                                             "operator": "Exists"}),
                                    "Only the tolerations of the EDH node pool"),
    "node-name": (lambda j: _pod(j).__setitem__("nodeName", "ip-10-40-0-10.example.internal"), "default scheduler"),
    "other-scheduler": (lambda j: _pod(j).__setitem__("schedulerName", "kai-scheduler"), "default scheduler"),
    "other-service-account": (lambda j: _pod(j).__setitem__("serviceAccountName", "default"), "service account pai-edh-job"),
    "deprecated-service-account-field": (lambda j: _pod(j).__setitem__("serviceAccount", "default"),
                                         "service account pai-edh-job"),
    "mounted-api-token": (lambda j: _pod(j).__setitem__("automountServiceAccountToken", True), "no Kubernetes API token"),
    "other-priority": (lambda j: _pod(j).__setitem__("priorityClassName", "system-cluster-critical"), "priority class"),
    "host-path-volume": (lambda j: _pod(j)["volumes"].append({"name": "host", "hostPath": {"path": "/"}}),
                         "Only the policy's emptyDir volumes"),
    "init-container": (lambda j: _pod(j).__setitem__("initContainers", [{"name": "x", "image": "busybox"}]),
                       "exactly one container"),
    "second-container": (lambda j: _pod(j)["containers"].append(copy.deepcopy(_pod(j)["containers"][0])),
                         "exactly one container"),
    "env-from-a-config-map": (lambda j: _pod(j)["containers"][0].__setitem__("envFrom", [{"configMapRef": {"name": "x"}}]),
                              "plain values"),
    "other-pool": (lambda j: _pod(j)["nodeSelector"].__setitem__("pai.edh/pool", "gpu-8x"), "EDH node pool gpu"),
    "extra-node-selector": (lambda j: _pod(j)["nodeSelector"].__setitem__("node.kubernetes.io/purpose", "gpu"),
                            "EDH node pool gpu"),
    "gpu-selector-left": (lambda j: _pod(j)["nodeSelector"].__setitem__("nvidia.com/gpu", "1"), "resource limits"),
    "no-deadline": (lambda j: j["spec"].pop("activeDeadlineSeconds"), "deadline of at most 86400"),
    "deadline-above-the-cap": (lambda j: j["spec"].__setitem__("activeDeadlineSeconds", 86401), "deadline of at most 86400"),
    "duplicate-policy-variable": (lambda j: _pod(j)["containers"][0]["env"].append({"name": "PAI_EDH_OWNER", "value": "x"}),
                                  "appears more than once"),
    "missing-policy-variable": (lambda j: _pod(j)["containers"][0].__setitem__(
        "env", [e for e in _pod(j)["containers"][0]["env"] if e["name"] != "CHECKPOINT_PREFIX"]), "did not complete"),
    "unpinned-other-image": (lambda j: _pod(j)["containers"][0].__setitem__("image", REGISTRY + "/isaac-lab:latest"),
                             "runs only"),
}


@pytest.mark.parametrize("name", sorted(TAMPERING))
def test_guard_refuses_a_completed_job_changed_in_one_field(name):
    change, message = TAMPERING[name]
    job = _completed_job()
    caller = CASES["caller"]
    request = admission.request_for(caller["user"], caller["groups"])
    assert admission.validate(POLICIES["validating_policy"], job, request) == (True, "")
    change(job)
    allowed, refusal = admission.validate(POLICIES["validating_policy"], admission.decoded(job), request)
    assert not allowed and message in refusal, refusal


def test_edh_refuses_a_gpu_field_that_is_not_a_number_before_kubernetes():
    form = {"image_uri": REGISTRY + "/isaac-lab:3.0.0-run1", "eks_cluster": "c", "job_name": "jdoe-x", "gpu": "two"}
    with pytest.raises(admission.EdhRefused):
        admission.edh_job_manifest(form, "jdoe", "edh-example")


def test_edh_manifest_matches_edh_26_11_0():
    form = {"image_uri": "img", "eks_cluster": "c", "job_name": "Jdoe-X", "gpu": "2", "cpu": "0.5", "memory": "2.5",
            "instance_type": "g6e.4xlarge", "envVars": "not json"}
    job = admission.edh_job_manifest(form, "jdoe", "edh-example")
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert job["metadata"] == {"name": "jdoe-x", "labels": {"edh_JobOwner": "jdoe", "edh_ClusterId": "edh-example"}}
    assert job["spec"]["ttlSecondsAfterFinished"] == 3600 and job["spec"]["backoffLimit"] == 4
    assert job["spec"]["template"]["spec"]["nodeSelector"] == {"node.kubernetes.io/instance-type": "g6e.4xlarge",
                                                               "nvidia.com/gpu": "2"}
    assert container["name"] == "example" and container["env"] == [] and container["command"] == []
    assert container["resources"]["limits"] == {"cpu": "500m", "memory": "2560Mi"}
    assert admission.edh_job_manifest({**form, "cpu": "1"}, "u", "c")["spec"]["template"]["spec"]["containers"][0][
        "resources"]["requests"]["cpu"] == "1.0"


# --------------------------------------------------------------------------------------- policy structure

def _all_expressions():
    for key in ("mutating_policy", "validating_policy"):
        spec = POLICIES[key]["spec"]
        for v in spec.get("variables", []):
            yield key, v["name"], v["expression"]
        for c in spec.get("matchConditions", []):
            yield key, c["name"], c["expression"]
        for m in spec.get("mutations", []):
            yield key, "mutation", m["jsonPatch"]["expression"]
        for i, v in enumerate(spec.get("validations", [])):
            yield key, f"validation {i}", v["expression"]
            if "messageExpression" in v:
                yield key, f"message {i}", v["messageExpression"]


@pytest.mark.parametrize("policy, name, expression", list(_all_expressions()))
def test_every_expression_is_in_the_evaluated_subset(policy, name, expression):
    # Raises CelUnsupported for anything the offline tests could not evaluate, and CelCompileError for what the API
    # server's compiler refuses (literals of mixed types, JSONPatch or jsonpatch.* outside the mutation).
    _Parser(expression, mutation=name == "mutation").parse()


@pytest.mark.parametrize("expression, mutation", [
    ("{'a': false, 'b': ['x']}", False),                                    # what the profile literal was
    ("[{'name': 'dshm', 'emptyDir': {'medium': 'Memory'}}]", False),          # a volume without dyn()
    ("{'rules': [{'action': 'Ignore', 'onPodConditions': [{'type': 'T'}]}]}", False),
    ("[JSONPatch{op: 'add', path: '/a', value: 1}]", False),                 # JSONPatch in a variable
    ("'/labels/' + jsonpatch.escapeKey('a/b')", False),                      # jsonpatch.* in a variable
])
def test_the_checker_refuses_what_the_api_server_compiler_refuses(expression, mutation):
    """These shapes failed on a live Kubernetes 1.37 API server; the offline evaluator refuses them the same way."""
    with pytest.raises(CelCompileError):
        _Parser(expression, mutation=mutation).parse()


@pytest.mark.parametrize("expression, mutation", [
    ("{'a': dyn(false), 'b': dyn(['x'])}", False),
    ("[{'name': dyn('dshm'), 'emptyDir': dyn({'medium': 'Memory'})}]", False),
    ("{'cpu': string(1), 'memory': '1Gi'}", False),
    ("[JSONPatch{op: 'add', path: '/a', value: 1}]", True),
    ("'/labels/' + jsonpatch.escapeKey('a/b')", True),
])
def test_the_checker_accepts_the_shapes_the_api_server_compiles(expression, mutation):
    _Parser(expression, mutation=mutation).parse()


def test_policies_act_only_on_job_creation_in_the_namespace():
    for key in ("mutating_policy", "validating_policy"):
        spec = POLICIES[key]["spec"]
        assert spec["failurePolicy"] == "Fail"
        assert spec["matchConstraints"] == {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": INPUTS["namespace"]}},
            "resourceRules": [{"apiGroups": ["batch"], "apiVersions": ["v1"], "operations": ["CREATE"],
                               "resources": ["jobs"]}]}
        assert POLICIES[key]["apiVersion"] == "admissionregistration.k8s.io/v1"
    mutating = POLICIES["mutating_policy"]["spec"]
    assert mutating["reinvocationPolicy"] == "Never"
    assert "pai-edh-submitters" in mutating["matchConditions"][0]["expression"]
    assert POLICIES["validating_binding"]["spec"] == {"policyName": "pai-edh-job-guard", "validationActions": ["Deny"]}
    assert POLICIES["mutating_binding"]["spec"] == {"policyName": "pai-edh-job-shape"}
    # The guard keeps the default reason (Invalid, HTTP 422): with Forbidden EDH would retry every refusal once.
    assert not any("reason" in v for v in POLICIES["validating_policy"]["spec"]["validations"])


def test_checks_that_need_the_profile_pass_when_no_profile_resolved():
    """Only the profile check refuses an unknown profile; the others must not fail with an evaluation error."""
    for i, v in enumerate(POLICIES["validating_policy"]["spec"]["validations"]):
        if "variables.profile." in v["expression"]:
            assert v["expression"].startswith("!variables.known ||"), f"validation {i}"


# ------------------------------------------------------------------------------------- the evaluator itself

@pytest.mark.parametrize("expression, expected", [
    ("1 + 2 == 3 && 'a' + 'b' == 'ab'", True),
    ("[1, 2] + [3] == [1, 2, 3]", True),
    ("{'a': 1}.a == 1 && 'a' in {'a': 1} && !('b' in {'a': 1})", True),
    ("[1, 2, 3].filter(x, x > 1).map(x, x * 2) == [4, 6]", True),
    ("[].all(x, x > 1) && ![1].exists(x, x > 1)", True),
    ("{'b': 1, 'a': 2}.all(k, k in ['a', 'b'])", True),
    ("['a', 'b'].join(', ')", "a, b"),
    ("'600'.matches('^[0-9]{2,6}$') && !'600\\n'.matches('^[0-9]{2,6}$')", True),
    ("quantity('1024Mi').compareTo(quantity('1Gi')) == 0 && quantity('1.0').compareTo(quantity('1')) == 0", True),
    ("quantity('500m').isInteger()", False),
    ("quantity('4').asInteger() == 4", True),
    ("jsonpatch.escapeKey('nvidia.com/gpu~x')", "nvidia.com~1gpu~0x"),
    ("int('42') + 1", 43),
    ("string(7) + string(true)", "7true"),
    ("1 == 'a'", False),
    ("false && {'a': 1}.b == 1", False),
    ("true || {'a': 1}.b == 1", True),
    ("{'a': 1}.b == 1 || true", True),
    ("[{'a': 1}.b == 1, true][1]", None),  # list construction evaluates every element: an error
])
def test_evaluator_semantics(expression, expected):
    mutation = "jsonpatch." in expression or "JSONPatch{" in expression   # declared only in a mutation's patch
    if expected is None:
        with pytest.raises(CelError):
            Evaluator({}, {}).evaluate(expression, mutation)
    else:
        assert Evaluator({}, {}).evaluate(expression, mutation) == expected


@pytest.mark.parametrize("expression", [
    "{'a': 1}.b", "[1][1]", "1 + 'a'", "'a' < 1", "!1", "int('1.5')", "quantity('1x')", "[1].all(x, x)",
    "has([].x)",
])
def test_evaluator_refuses_what_cel_refuses(expression):
    with pytest.raises(CelError):
        Evaluator({}, {}).evaluate(expression)


@pytest.mark.parametrize("expression", ["1.5 > 1", "a.b(c, d, e)", "[1].map(x, x > 0, x)", "`raw`", "x ? y"])
def test_evaluator_refuses_cel_outside_its_subset(expression):
    with pytest.raises((CelUnsupported, CelError)):
        Evaluator({}, {}).evaluate(expression)


@pytest.mark.parametrize("raw, canonical", [
    ("1.0", "1"), ("2.0", "2"), ("500m", "500m"), ("1.5", "1500m"), ("1000", "1k"), ("1024Mi", "1Gi"),
    ("16384Mi", "16Gi"), ("1536Mi", "1536Mi"), ("2097152Mi", "2Ti"), ("65536Mi", "64Gi"), (4, "4"), ("0", "0"),
])
def test_quantities_are_canonical_as_the_api_server_stores_them(raw, canonical):
    assert canonical_quantity(raw) == canonical
    assert Quantity.parse(canonical).value == Quantity.parse(str(raw)).value


def test_json_patch_add_replace_remove_test():
    doc = {"a": {"b": [1, 2]}, "c": 1}
    out = apply_json_patch(doc, [{"op": "add", "path": "/a/b/-", "value": 3}, {"op": "add", "path": "/a/x~1y", "value": 1},
                                 {"op": "replace", "path": "/c", "value": 2}, {"op": "remove", "path": "/a/b/0"},
                                 {"op": "test", "path": "/c", "value": 2}])
    assert out == {"a": {"b": [2, 3], "x/y": 1}, "c": 2} and doc == {"a": {"b": [1, 2]}, "c": 1}
    with pytest.raises(CelError):
        apply_json_patch(doc, [{"op": "add", "path": "/missing/x", "value": 1}])


# ---------------------------------------------------------------------- opt-in: a real API server on loopback

LIVE_ASSETS = os.environ.get("PAI_EDH_KUBE_ASSETS", "")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def _issue(d: Path, name: str, subject: str, server: bool = False) -> None:
    _openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / f"{name}.key"), "-subj", subject,
             "-out", str(d / f"{name}.csr"))
    ext = d / f"{name}.ext"
    ext.write_text("subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n" if server
                   else "extendedKeyUsage=clientAuth\n")
    _openssl("x509", "-req", "-in", str(d / f"{name}.csr"), "-CA", str(d / "ca.crt"), "-CAkey", str(d / "ca.key"),
             "-CAcreateserial", "-days", "1", "-extfile", str(ext), "-out", str(d / f"{name}.crt"))


class _Api:
    def __init__(self, port: int, d: Path, identity: str):
        self.ctx = ssl.create_default_context(cafile=str(d / "ca.crt"))  # verification stays on
        self.ctx.load_cert_chain(str(d / f"{identity}.crt"), str(d / f"{identity}.key"))
        self.port = port

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=10)
        try:
            conn.request(method, path, body=json.dumps(body) if body is not None else None,
                         headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            data = response.read()
            return response.status, (json.loads(data) if data.startswith(b"{") else {"raw": data.decode()})
        finally:
            conn.close()


@pytest.fixture(scope="module")
def live_api(tmp_path_factory):
    assets = Path(LIVE_ASSETS)
    if not (assets / "kube-apiserver").is_file() or not (assets / "etcd").is_file() or not shutil.which("openssl"):
        pytest.skip("needs PAI_EDH_KUBE_ASSETS with kube-apiserver and etcd (1.36 or later), and openssl")
    d = tmp_path_factory.mktemp("kube")
    _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "ca.key"), "-subj",
             "/CN=pai-edh-policy-test-ca", "-days", "1", "-out", str(d / "ca.crt"))
    _issue(d, "server", "/CN=127.0.0.1", server=True)
    _issue(d, "admin", "/O=system:masters/CN=policy-test-admin")
    _issue(d, "edh", "/O=pai-edh-submitters/CN=edh-controller")
    _openssl("genrsa", "-out", str(d / "sa.key"), "2048")
    _openssl("rsa", "-in", str(d / "sa.key"), "-pubout", "-out", str(d / "sa.pub"))
    etcd_port, peer_port, api_port = _free_port(), _free_port(), _free_port()
    procs = [subprocess.Popen([
        str(assets / "etcd"), "--data-dir", str(d / "etcd"),
        "--listen-client-urls", f"http://127.0.0.1:{etcd_port}", "--advertise-client-urls", f"http://127.0.0.1:{etcd_port}",
        "--listen-peer-urls", f"http://127.0.0.1:{peer_port}",
        "--initial-advertise-peer-urls", f"http://127.0.0.1:{peer_port}",
        "--initial-cluster", f"default=http://127.0.0.1:{peer_port}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
    log = open(d / "apiserver.log", "w")
    procs.append(subprocess.Popen([
        str(assets / "kube-apiserver"), f"--etcd-servers=http://127.0.0.1:{etcd_port}",
        "--bind-address=127.0.0.1", "--advertise-address=127.0.0.1", f"--secure-port={api_port}",
        f"--tls-cert-file={d / 'server.crt'}", f"--tls-private-key-file={d / 'server.key'}",
        f"--client-ca-file={d / 'ca.crt'}", "--authorization-mode=RBAC",
        f"--service-account-issuer=https://127.0.0.1:{api_port}", f"--service-account-key-file={d / 'sa.pub'}",
        f"--service-account-signing-key-file={d / 'sa.key'}", "--service-cluster-ip-range=10.0.0.0/24",
        "--disable-admission-plugins=ServiceAccount"],
        stdout=subprocess.DEVNULL, stderr=log))
    admin, edh = _Api(api_port, d, "admin"), _Api(api_port, d, "edh")
    try:
        deadline = time.time() + 60
        while True:
            try:
                if admin.call("GET", "/readyz")[0] == 200:
                    break
            except OSError:
                pass
            if time.time() > deadline:
                pytest.fail("the local API server did not become ready; see " + str(d / "apiserver.log"))
            time.sleep(0.5)
        ns = INPUTS["namespace"]
        setup = [
            ("/api/v1/namespaces", {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}}),
            (f"/apis/rbac.authorization.k8s.io/v1/namespaces/{ns}/roles", {
                "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": {"name": "pai-edh-submitter"},
                "rules": [{"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create", "get", "list", "delete"]},
                          {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]}]}),
            (f"/apis/rbac.authorization.k8s.io/v1/namespaces/{ns}/rolebindings", {
                "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": {"name": "pai-edh-submitters"},
                "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "pai-edh-submitter"},
                "subjects": [{"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": "pai-edh-submitters"}]}),
            ("/apis/admissionregistration.k8s.io/v1/mutatingadmissionpolicies", POLICIES["mutating_policy"]),
            ("/apis/admissionregistration.k8s.io/v1/mutatingadmissionpolicybindings", POLICIES["mutating_binding"]),
            ("/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicies", POLICIES["validating_policy"]),
            ("/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicybindings", POLICIES["validating_binding"]),
        ]
        for path, body in setup:
            status, reply = admin.call("POST", path, body)
            assert status in (200, 201), (path, status, reply)
        # The API server picks policies up asynchronously: wait until the first allowed case is completed.
        probe = next(c for c in CASES["cases"] if c["expect"]["allowed"])
        deadline = time.time() + 60
        while True:
            status, reply = edh.call("POST", f"/apis/batch/v1/namespaces/{ns}/jobs?dryRun=All", _case_job(probe))
            if status == 201 and reply.get("spec", {}).get("template", {}).get("spec", {}).get("priorityClassName"):
                break
            if time.time() > deadline:
                pytest.fail(f"the policies did not take effect: {status} {reply}")
            time.sleep(1)
        yield {"admin": admin, "edh": edh, "namespace": ns}
    finally:
        for p in reversed(procs):
            p.terminate()
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
        log.close()


@pytest.mark.skipif(not LIVE_ASSETS, reason="opt-in: set PAI_EDH_KUBE_ASSETS (kube-apiserver and etcd, 1.36 or later)")
@pytest.mark.parametrize("case", CASES["cases"], ids=[c["name"] for c in CASES["cases"]])
def test_edh_job_through_a_real_api_server(live_api, case):
    # A creator outside EDH's group has no RBAC in the namespace; the cluster administrator stands in for it, so
    # the request reaches admission and the guard's refusal is what is checked.
    api = live_api["admin"] if "caller" in case else live_api["edh"]
    status, reply = api.call("POST", f"/apis/batch/v1/namespaces/{live_api['namespace']}/jobs?dryRun=All",
                             _case_job(case))
    allowed = status == 201
    _check(case, allowed, reply.get("message", ""), reply if allowed else {}, None)


@pytest.mark.skipif(not LIVE_ASSETS, reason="opt-in: set PAI_EDH_KUBE_ASSETS (kube-apiserver and etcd, 1.36 or later)")
def test_edh_group_cannot_create_jobs_outside_the_namespace(live_api):
    job = _case_job(CASES["cases"][0])
    status, _ = live_api["edh"].call("POST", "/apis/batch/v1/namespaces/default/jobs?dryRun=All", copy.deepcopy(job))
    assert status == 403
