"""Tests for `pai edh eks` (pai/edh/cmd_eks.py) and the EKS front-door calls (pai/edh/eks_backend.py).

Offline. The real ``EdhClient`` talks to a fake transport that replays ``fixtures/eks``: EDH 26.11.0's replies built
from its code (``containers/eks/list_clusters.py``, ``jobs.py``, ``job.py``, ``containers/ecr/repository.py``; the
listing is the kubernetes-client ``to_dict()`` of each Job, snake_case, keyed by UID), with placeholder values. The
team's EKS settings come from a front door's metadata as ``edh-on-aws/modules/eks-front-door`` writes it, through
``eks_backend.team_block`` (what ``pai edh init`` records). AWS is a fake session where a test needs one.

Both directions are covered: the engineer's jobs go out exactly as EDH reads them (namespace always sent, the
profile's image and shape, never an owner field; the cluster listing and the image catalogue always without query
parameters); clusters that are not visible, not approved, below Kubernetes 1.36 or switched off, secrets,
names EDH would mangle, shapes the front door refuses, other users' or finished jobs, missing confirmations, token
scopes without the EKS paths and EDH's feature flag are refused with nothing sent.
"""

from __future__ import annotations

import copy
import inspect
import json
import pathlib
import re
import types
import urllib.parse
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from pai.edh import cmd_batch, cmd_eks, cmd_run, pricing
from pai.edh import eks_backend as eks
from pai.edh.client import EdhClient, EdhFeatureUnavailable, EdhTimeoutError, EdhTransportError
from pai.edh.config import EdhSettings
from pai.edh.credentials import TokenStore

HERE = pathlib.Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures" / "eks"
REPO = HERE.parents[1]

TOKEN = "edh_" + "K" * 48
USER = "jdoe"
API = "/api/containers/eks"
ECR = "/api/containers/ecr/repository"
CLUSTER = "pai-dev-gpu"
OTHER = "other-eks"
NOW = datetime(2026, 12, 18, 9, 12, 5, tzinfo=timezone.utc)
REGISTRY = "111122223333.dkr.ecr.eu-west-1.amazonaws.com"
ISAAC = f"{REGISTRY}/physical-ai/isaac-lab@sha256:" + "3f9c0a1b2c3d" * 5 + "3f9c"
COSMOS = f"{REGISTRY}/physical-ai/cosmos3@sha256:" + "b7e1d2c3a4f5" * 5 + "b7e1"
RUNNING = "gpu-check-jdoe-261218-091205"      # the default job name at NOW, and the fixture's running job
SUCCEEDED = "isaac-lab-ppo-261218-080000-7f3a"
DEADLINE = "gpu-check-jdoe-261217-230000"
EXIT_1 = "gpu-check-jdoe-261218-070000"
PENDING = "gpu-check-jdoe-261218-085000"
STARTING = "gpu-check-jdoe-261218-091000"
LOG_GROUP = "/physical-ai/dev/edh/eks/pai-dev-gpu"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def reply(name: str) -> dict:
    return copy.deepcopy(fixture(name)["response"])


def error(key: str) -> dict:
    return copy.deepcopy(fixture("errors.json")[key])


def metadata(**changes) -> dict:
    value = copy.deepcopy(fixture("front_door_metadata.json")["value"])
    value.update(changes)
    return value


def team(*metas, default=None) -> dict:
    """The team's edh.eks block, as `pai edh init` records it from the front doors' metadata."""
    return eks.team_block(metas or (metadata(),), default)


def listing(jobs: dict) -> dict:
    return {"status": 200, "content_type": "application/json", "body": {"success": True, "message": jobs}}


def fixture_jobs() -> dict:
    return reply("jobs.json")["body"]["message"]


def job_named(name: str) -> dict:
    return copy.deepcopy(next(j for j in fixture_jobs().values() if j["metadata"]["name"] == name))


def renamed(item: dict, name: str, uid: str) -> dict:
    """A fixture Job under another name, as EDH lists the Job it has just created."""
    item = copy.deepcopy(item)
    item["metadata"]["name"], item["metadata"]["uid"] = name, uid
    return item


class FakeTransport:
    """EDH's EKS endpoints: replays fixture replies, records every request (no sockets).

    After a successful POST the listing also shows the created Job, completed as the front door's policies
    complete it (``created_shape``: a copy of the fixture's running Job under the posted name)."""

    def __init__(self, routes: dict):
        self.routes = dict(routes)
        self.calls: list = []
        self.created: dict = {}
        self.created_shape = job_named(RUNNING)

    def send(self, method, target, headers, body, timeout, max_bytes=None):
        parts = urllib.parse.urlsplit(target)
        call = {"method": method, "path": parts.path, "query": parts.query,
                "params": dict(urllib.parse.parse_qsl(parts.query)),
                "form": dict(urllib.parse.parse_qsl(body.decode())) if body else {}, "headers": dict(headers)}
        self.calls.append(call)
        route = self.routes.get((method, parts.path))
        if route is None:
            return 404, {"Content-Type": "text/plain"}, b"Not Found"
        response = route(call) if callable(route) else route
        if isinstance(response, BaseException):
            raise response
        if (method, parts.path) == ("POST", f"{API}/job") and response["status"] == 200:
            name = call["form"]["job_name"]
            uid = f"6e1d2c3b-0000-4000-8000-00000000{len(self.created):04x}f0"
            self.created[name] = renamed(self.created_shape, name, uid)
        body_out = json.dumps(response["body"]).encode()
        return response["status"], {"Content-Type": response.get("content_type", "application/json")}, body_out

    def jobs(self, call):
        jobs = fixture_jobs()
        for name, item in self.created.items():
            jobs = {uid: j for uid, j in jobs.items() if j["metadata"]["name"] != name}
            jobs[item["metadata"]["uid"]] = item
        return listing(jobs)


class Harness:
    def __init__(self, *, user: str = USER, eks_block=None, routes: dict | None = None, region="eu-west-1"):
        self.settings = EdhSettings(cluster_id="edh-example", endpoint="https://edh.example.com", user=user,
                                    region=region)
        self.settings.eks = team() if eks_block is None else eks_block
        self.transport = FakeTransport({})
        self.transport.routes.update({
            ("GET", f"{API}/list_clusters"): reply("list_clusters.json"),
            ("GET", f"{API}/jobs"): self.transport.jobs,
            ("POST", f"{API}/job"): reply("submit_ok.json"),
            ("DELETE", f"{API}/job"): reply("delete_ok.json"),
            ("GET", ECR): reply("ecr_repository.json"),
        })
        self.transport.routes.update(routes or {})
        store = TokenStore(self.settings, layers=("env",), environ={"PAI_EDH_TOKEN": TOKEN, "PAI_EDH_USER": user})
        self.client = EdhClient(self.settings, store=store, transport=self.transport, sleep=lambda _s: None)

    def run(self, *args, input=None):
        return CliRunner().invoke(cmd_eks.eks_group, list(args), input=input,
                                  obj={"settings": self.settings, "client": self.client})

    def calls(self, method: str, suffix: str) -> list:
        path = suffix if suffix.startswith("/") else f"{API}/{suffix}"
        return [c for c in self.transport.calls if c["method"] == method and c["path"] == path]

    def posts(self) -> list:
        return self.calls("POST", "job")

    def deletes(self) -> list:
        return self.calls("DELETE", "job")


def doc(result) -> dict:
    return json.loads(result.stdout)


def env_of(form: dict) -> dict:
    return {e["name"]: e["value"] for e in json.loads(form["envVars"])}


class FakeLogs:
    def __init__(self, events=None, error=None):
        self.events = list(events or [])
        self.error = error
        self.requests: list = []

    def filter_log_events(self, **kwargs):
        self.requests.append(kwargs)
        if self.error is not None:
            raise self.error
        start = kwargs.get("startTime", 0)
        return {"events": [e for e in self.events if e["timestamp"] >= start]}


class FakeEks:
    def __init__(self, versions):
        self.versions = versions
        self.requests: list = []

    def describe_cluster(self, name):
        self.requests.append(name)
        if name not in self.versions:
            raise RuntimeError("ResourceNotFoundException")
        return {"cluster": {"name": name, "version": self.versions[name]}}


class FakeSession:
    def __init__(self, **clients):
        self.clients = clients

    def client(self, service, region_name=None):
        return self.clients[service]


def client_error(code: str):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": code}}, "FilterLogEvents")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """No AWS, a fixed clock, a known price, no waiting."""
    monkeypatch.setattr(eks, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(eks, "_now", lambda: NOW)
    monkeypatch.setattr(cmd_eks, "_now", lambda: NOW)
    monkeypatch.setattr(cmd_eks, "_sleep", lambda seconds: None)
    monkeypatch.setattr(cmd_eks, "price_quote", lambda instance_type, region, settings, client, reasons=None:
                        pricing.PriceQuote(3.00424, "aws-price-list", instance_type, region))


@pytest.fixture
def edh():
    return Harness()


# =============================================================================================================
# Fixtures are EDH's shapes, with placeholders only
# =============================================================================================================

def test_the_fixtures_have_edhs_shapes_and_no_environment_value():
    jobs = fixture_jobs()
    for uid, item in jobs.items():
        assert item["metadata"]["uid"] == uid                                     # keyed by UID
        assert {"pod_ips", "images", "eks_cluster"} <= set(item)                  # added by EDH's listing
        assert "service_account_name" in item["spec"]["template"]["spec"]       # snake_case (to_dict)
        assert "serviceAccountName" not in json.dumps(item)
        assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\+00:00", item["metadata"]["creation_timestamp"])
        assert item["metadata"]["labels"] == {"edh_ClusterId": "edh-example", "edh_JobOwner": USER}
    text = "".join(p.read_text() for p in FIXTURES.glob("*.json"))
    assert set(re.findall(r"\b\d{12}\b", text)) <= {"111122223333"}
    assert "us-west-2" not in text and TOKEN not in text
    assert fixture("list_clusters.json")["response"]["body"]["message"] == [OTHER, CLUSTER]


# =============================================================================================================
# clusters
# =============================================================================================================

def test_clusters_lists_what_edh_shows_with_the_team_record_and_marks_unapproved_ones(edh):
    result = edh.run("clusters", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    rows = {r["name"]: r for r in data["clusters"]}
    assert rows[CLUSTER]["status"] == "ready" and rows[CLUSTER]["approved"] and rows[CLUSTER]["default"]
    assert rows[CLUSTER]["namespace"] == "edh-jobs" and rows[CLUSTER]["kubernetes_version"] == "1.36"
    assert rows[CLUSTER]["profiles"] == ["cosmos-debug", "gpu-check", "isaac-lab-ppo"]
    assert rows[CLUSTER]["max_gpus_per_job"] == 1
    assert rows[OTHER]["status"] == "not-approved" and not rows[OTHER]["approved"]
    assert any(f"cluster {OTHER} is visible" in w for w in doc(result)["warnings"])
    [call] = edh.calls("GET", "list_clusters")
    assert call["query"] == "", "the cluster listing is always called without query parameters"
    assert len(edh.transport.calls) == 1


def test_clusters_without_a_visible_cluster_says_what_to_deploy():
    harness = Harness(routes={("GET", f"{API}/list_clusters"): listing([])})
    result = harness.run("clusters")
    assert result.exit_code == 0
    assert "no EKS cluster is visible" in result.stderr
    assert "edh-on-aws/eks" in result.stderr and "Kubernetes 1.36 or later" in result.stderr


def test_clusters_reads_the_version_of_an_unapproved_cluster_with_the_callers_own_credentials(monkeypatch):
    fake = FakeEks({OTHER: "1.35", CLUSTER: "1.36"})
    monkeypatch.setattr(eks, "aws_session", lambda settings, region: FakeSession(eks=fake))
    result = Harness().run("clusters", "--json")
    assert result.exit_code == 0, result.output
    rows = {r["name"]: r for r in doc(result)["data"]["clusters"]}
    assert rows[OTHER]["kubernetes_version"] == "1.35" and rows[OTHER]["version_source"] == "aws"
    assert "Kubernetes 1.35" in rows[OTHER]["reason"] and "1.36 or later" in rows[OTHER]["reason"]
    assert rows[CLUSTER]["version_source"] == "team settings"
    assert fake.requests == [OTHER], "the front door's own record is trusted; only the unknown cluster is read"


def test_clusters_marks_a_recorded_version_below_1_36_unsupported():
    result = Harness(eks_block=team(metadata(kubernetes_version="1.35"))).run("clusters", "--json")
    rows = {r["name"]: r for r in doc(result)["data"]["clusters"]}
    assert rows[CLUSTER]["status"] == "unsupported" and "1.36 or later" in rows[CLUSTER]["reason"]


def test_clusters_shows_a_recorded_front_door_that_edh_does_not_show():
    harness = Harness(routes={("GET", f"{API}/list_clusters"): listing([OTHER])})
    rows = {r["name"]: r for r in doc(harness.run("clusters", "--json"))["data"]["clusters"]}
    assert rows[CLUSTER]["status"] == "not-visible" and "visibility tag" in rows[CLUSTER]["reason"]


def test_feature_flag_denial_exits_3_with_the_eks_hint():
    harness = Harness(routes={("GET", f"{API}/list_clusters"): error("feature_denied")})
    result = harness.run("clusters", "--json")
    assert result.exit_code == 3
    err = doc(result)["error"]
    assert err["code"] == "auth" and "CONTAINERS_MANAGEMENT_EKS" in err["hint"]


def test_a_token_without_the_eks_paths_exits_3_with_the_login_hint():
    harness = Harness(routes={("GET", f"{API}/list_clusters"): error("scope_denied")})
    result = harness.run("clusters", "--json")
    assert result.exit_code == 3
    assert "pai edh login" in doc(result)["error"]["hint"] and "EKS paths" in doc(result)["error"]["hint"]


def test_not_logged_in_exits_3_without_a_call():
    harness = Harness()
    harness.client = EdhClient(harness.settings, store=TokenStore(harness.settings, layers=("env",), environ={}),
                               transport=harness.transport)
    result = harness.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 3 and harness.transport.calls == []


# =============================================================================================================
# submit: what is sent
# =============================================================================================================

def test_submit_sends_exactly_edhs_form_with_the_namespace_and_the_profile(edh):
    result = edh.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 0, result.output
    [post] = edh.posts()
    form = post["form"]
    assert set(form) == {"image_uri", "eks_cluster", "namespace", "job_name", "cpu", "memory", "gpu", "envVars"}
    assert form["image_uri"] == ISAAC, "the profile's image, pinned by digest"
    assert form["eks_cluster"] == CLUSTER and form["namespace"] == "edh-jobs"
    assert form["job_name"] == RUNNING
    assert (form["cpu"], form["memory"], form["gpu"]) == ("4", "16", "1")   # memory in GiB: EDH writes Mi
    assert json.loads(form["envVars"]) == [{"name": "PAI_EDH_PROFILE", "value": "gpu-check"},
                                           {"name": "PAI_EDH_TIMEOUT_SECONDS", "value": "900"}]
    assert post["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    # The visible clusters first, then the one POST, then one listing that verifies the job's shape.
    assert [(c["method"], c["path"].rsplit("/", 1)[-1]) for c in edh.transport.calls] == [
        ("GET", "list_clusters"), ("POST", "job"), ("GET", "jobs")]
    assert edh.calls("GET", "jobs")[0]["params"] == {"cluster": CLUSTER, "namespace": "edh-jobs"}
    data = doc(result)["data"]
    assert data["verified"] is True and data["uid"] and data["profile"] == "gpu-check" and data["owner"] == USER
    assert data["timeout_seconds"] == 900 and data["price"]["amount"] == 3.00424
    assert data["portal_url"] == "https://edh.example.com/containers/eks/list?namespace=edh-jobs"
    assert data["next_steps"] == [f"pai edh eks show {RUNNING} --cluster {CLUSTER}",
                                  f"pai edh eks logs {RUNNING} --cluster {CLUSTER} --follow"]


def test_submit_never_sends_an_owner_field_the_token_or_an_instance_type(edh):
    edh.run("submit", "--entry", "gpu-check", "--yes", "--json")
    form = edh.posts()[0]["form"]
    assert not eks.NEVER_SENT & set(form) and "instance_type" not in form
    assert TOKEN not in json.dumps(form)
    assert edh.posts()[0]["headers"]["X-Edh-User"] == USER, "the owner is the token's user, in the headers only"


def test_human_submit_prints_the_name_on_stdout_and_the_summary_on_stderr(edh):
    result = edh.run("submit", "--entry", "gpu-check", "--yes")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == RUNNING
    assert "namespace edh-jobs" in result.stderr and "physical-ai/isaac-lab@sha256:3f9c0a1b2c3d" in result.stderr
    assert "$3.00/h" in result.stderr and "scales up from zero" in result.stderr
    assert REGISTRY not in result.output, "images are shown without the registry host"


def test_the_default_job_name_is_sanitized_and_fits_the_front_doors_rule():
    assert eks.default_job_name("gpu-check", "j.doe_x", NOW) == "gpu-check-j-doe-x-261218-091205"
    long_name = eks.default_job_name("a" * 32, "b" * 32, NOW)
    assert len(long_name) == 51 and eks.JOB_NAME_RE.match(long_name) and "-bbbbbbbb-" in long_name
    for base, user in (("gpu-check", None), ("Cosmos_Debug", "Ann.Lee"), ("x", "a" * 40), ("--", "--")):
        name = eks.default_job_name(base, user, NOW)
        assert eks.JOB_NAME_RE.match(name) and len(name) <= 51 and name.endswith("261218-091205")


@pytest.mark.parametrize("name", ["Upper", "with.dot", "a" * 52, "-lead", "trail-", "under_score"])
def test_job_names_edh_would_mangle_are_refused_before_anything_is_sent(edh, name):
    result = edh.run("submit", "--entry", "gpu-check", "--name", name, "--yes", "--json")
    assert result.exit_code == 2 and "1 to 51 characters" in doc(result)["error"]["message"]
    assert edh.transport.calls == []


def test_a_user_name_that_is_no_label_value_exits_2_before_anything_is_sent():
    harness = Harness(user="jdoe.")
    result = harness.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 2 and "not a valid Kubernetes label value" in doc(result)["error"]["message"]
    assert harness.transport.calls == []


def test_secret_names_and_values_are_refused_and_never_printed(edh):
    secret = "edh_" + "S" * 48
    for pair in ("HF_TOKEN=hf_xyz", "DB_PASSWORD=x", f"TASK={secret}"):
        result = edh.run("submit", "--entry", "isaac-lab-ppo", "--env", pair, "--yes", "--json")
        assert result.exit_code == 2 and "looks like a secret" in doc(result)["error"]["message"]
        assert secret not in result.output and "hf_xyz" not in result.output
    assert edh.posts() == []


def test_env_names_are_the_profiles_settings_only(edh):
    ok = edh.run("submit", "--entry", "isaac-lab-ppo", "--env", "TASK=Isaac-Velocity-Flat-G1-v0",
                 "--env", "NUM_ENVS=256", "--yes", "--json")
    assert ok.exit_code == 0, ok.output
    assert env_of(edh.posts()[0]["form"]) == {"PAI_EDH_PROFILE": "isaac-lab-ppo", "PAI_EDH_TIMEOUT_SECONDS": "1800",
                                              "TASK": "Isaac-Velocity-Flat-G1-v0", "NUM_ENVS": "256"}
    for pair, words in (("FOO=1", "not a setting of job profile isaac-lab-ppo"),
                        ("AWS_REGION=x", "the front door sets it"),
                        ("NVIDIA_VISIBLE_DEVICES=all", "are reserved"),
                        ("PAI_EDH_PROFILE=gpu-check", "choose the profile with --entry"),
                        ("PAI_EDH_TIMEOUT_SECONDS=60", "--timeout"),
                        ("TASK", "use NAME=VALUE")):
        result = edh.run("submit", "--entry", "isaac-lab-ppo", "--env", pair, "--yes", "--json")
        assert result.exit_code == 2 and words in doc(result)["error"]["message"], (pair, result.output)
    assert len(edh.posts()) == 1


def test_a_run_id_must_equal_the_job_name(edh):
    refused = edh.run("submit", "--entry", "gpu-check", "--env", "PAI_RUN_ID=another-run", "--yes", "--json")
    assert refused.exit_code == 2 and "must equal the job name" in doc(refused)["error"]["message"]
    ok = edh.run("submit", "--entry", "gpu-check", "--name", "jdoe-probe-01", "--env", "PAI_RUN_ID=jdoe-probe-01",
                 "--yes", "--json")
    assert ok.exit_code == 0, ok.output
    assert env_of(edh.posts()[0]["form"])["PAI_RUN_ID"] == "jdoe-probe-01" and len(edh.posts()) == 1


def test_command_and_args_only_for_profiles_that_allow_them(edh):
    refused = edh.run("submit", "--entry", "gpu-check", "--command", '["bash", "-c", "id"]', "--yes", "--json")
    assert refused.exit_code == 2 and "runs a fixed command" in doc(refused)["error"]["message"]
    assert edh.posts() == []
    allowed = edh.run("submit", "--entry", "cosmos-debug", "--command", '["python", "probe.py"]',
                      "--args", '["--seed", "1"]', "--yes", "--json")
    assert allowed.exit_code == 0, allowed.output
    form = edh.posts()[0]["form"]
    assert json.loads(form["overrideCommands"]) == ["python", "probe.py"]
    assert json.loads(form["overrideArgs"]) == ["--seed", "1"]
    assert form["image_uri"] == COSMOS
    bad = edh.run("submit", "--entry", "cosmos-debug", "--command", "python probe.py", "--yes", "--json")
    assert bad.exit_code == 2 and "JSON list" in doc(bad)["error"]["message"]


def test_gpus_instance_type_cpu_and_memory_stay_within_the_profile(edh):
    for args, words in ((["--gpus", "2"], "runs with exactly 1 GPU"),
                        (["--gpus", "0"], "at least 1"),
                        (["--instance-type", "p5.48xlarge"], "not in node pool gpu"),
                        (["--memory-gb", "8"], "also its minimum"),
                        (["--memory-gb", "200"], "above the front door's limit of 128 GiB"),
                        (["--cpus", "64"], "above the front door's limit of 16 CPUs")):
        result = edh.run("submit", "--entry", "gpu-check", *args, "--yes", "--json")
        assert result.exit_code == 2 and words in doc(result)["error"]["message"], (args, result.output)
    assert edh.posts() == []
    result = edh.run("submit", "--entry", "gpu-check", "--instance-type", "g7.4xlarge", "--cpus", "8",
                     "--memory-gb", "32", "--gpus", "1", "--yes", "--json")
    assert result.exit_code == 0, result.output
    form = edh.posts()[0]["form"]
    assert (form["instance_type"], form["cpu"], form["memory"], form["gpu"]) == ("g7.4xlarge", "8", "32", "1")
    assert any("may not fit a node" in w for w in doc(result)["warnings"])


def test_the_run_time_defaults_to_the_profiles_and_stays_within_its_limit(edh):
    assert edh.run("submit", "--entry", "gpu-check", "--timeout", "30m", "--yes", "--json").exit_code == 0
    assert env_of(edh.posts()[0]["form"])["PAI_EDH_TIMEOUT_SECONDS"] == "1800"
    for value, words in (("31m", "above job profile gpu-check's limit of 30m"), ("30s", "at least 60 seconds"),
                         ("soon", "not a duration")):
        result = edh.run("submit", "--entry", "gpu-check", "--timeout", value, "--yes", "--json")
        assert result.exit_code == 2 and words in doc(result)["error"]["message"], (value, result.output)
    assert len(edh.posts()) == 1


def test_dry_run_sends_nothing_and_prints_the_exact_form(edh):
    result = edh.run("submit", "--entry", "gpu-check", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["dry_run"] is True and data["request"]["method"] == "POST" and data["request"]["path"] == f"{API}/job"
    assert edh.posts() == [] and [c["method"] for c in edh.transport.calls] == ["GET"]
    edh.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert data["request"]["form"] == edh.posts()[0]["form"], "the dry run shows exactly what a submit sends"


def test_a_submit_needs_a_confirmation(edh, monkeypatch):
    unattended = edh.run("submit", "--entry", "gpu-check", "--json")
    assert unattended.exit_code == 2 and "--yes" in doc(unattended)["error"]["message"]
    monkeypatch.setattr(cmd_batch, "_interactive", lambda: True)
    declined = edh.run("submit", "--entry", "gpu-check", input="n\n")
    assert declined.exit_code == 1
    assert edh.posts() == []


def test_submit_picks_the_profile_by_its_image(edh):
    assert edh.run("submit", "--image", "physical-ai/cosmos3:nano-run1", "--yes", "--json").exit_code == 0
    assert edh.posts()[0]["form"]["image_uri"] == COSMOS
    assert env_of(edh.posts()[0]["form"])["PAI_EDH_PROFILE"] == "cosmos-debug"
    ambiguous = edh.run("submit", "--image", "physical-ai/isaac-lab", "--yes", "--json")
    assert ambiguous.exit_code == 2 and "gpu-check, isaac-lab-ppo" in doc(ambiguous)["error"]["message"]
    unknown = edh.run("submit", "--image", "other-team/tools:v1", "--yes", "--json")
    assert unknown.exit_code == 4 and "runs the images of its job profiles only" in doc(unknown)["error"]["hint"]
    neither = edh.run("submit", "--yes", "--json")
    assert neither.exit_code == 2 and "pass --entry" in doc(neither)["error"]["message"]
    mismatch = edh.run("submit", "--entry", "gpu-check", "--image", "physical-ai/cosmos3:nano-run1", "--yes", "--json")
    assert mismatch.exit_code == 2 and "drop --image" in doc(mismatch)["error"]["message"]
    assert len(edh.posts()) == 1


def test_an_unknown_profile_exits_4_and_names_the_offered_ones(edh):
    result = edh.run("submit", "--entry", "arena-smoke", "--yes", "--json")
    assert result.exit_code == 4
    assert "offers no job profile arena-smoke (it offers: cosmos-debug, gpu-check, isaac-lab-ppo)" in \
        doc(result)["error"]["message"]


# =============================================================================================================
# submit: clusters that cannot take the job
# =============================================================================================================

def test_no_visible_cluster_exits_4_with_what_to_deploy():
    harness = Harness(routes={("GET", f"{API}/list_clusters"): listing([])})
    result = harness.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 4 and "no EKS cluster is visible" in doc(result)["error"]["message"]
    assert "edh-on-aws/eks" in doc(result)["error"]["hint"] and harness.posts() == []


def test_a_visible_cluster_without_a_front_door_is_never_used(edh):
    result = edh.run("submit", "--entry", "gpu-check", "--cluster", OTHER, "--yes", "--json")
    assert result.exit_code == 4 and "not one of your team's EKS front doors" in doc(result)["error"]["message"]
    no_team = Harness(eks_block={})
    result = no_team.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 4 and "none of the visible EKS clusters" in doc(result)["error"]["message"]
    assert "pai edh init --refresh" in doc(result)["error"]["hint"]
    assert edh.posts() == [] and no_team.posts() == []
    hidden = edh.run("submit", "--entry", "gpu-check", "--cluster", "absent-eks", "--yes", "--json")
    assert hidden.exit_code == 4 and "is not visible" in doc(hidden)["error"]["message"]


def test_a_cluster_below_kubernetes_1_36_is_refused_with_a_clear_message(monkeypatch):
    recorded = Harness(eks_block=team(metadata(kubernetes_version="1.35")))
    result = recorded.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 4
    assert "runs Kubernetes 1.35" in doc(result)["error"]["message"]
    assert "1.36 or later" in doc(result)["error"]["message"] and "upgrades the cluster" in doc(result)["error"]["hint"]
    fake = FakeEks({OTHER: "1.35", CLUSTER: "1.35"})
    monkeypatch.setattr(eks, "aws_session", lambda settings, region: FakeSession(eks=fake))
    live = Harness().run("submit", "--entry", "gpu-check", "--cluster", OTHER, "--yes", "--json")
    assert live.exit_code == 4 and "runs Kubernetes 1.35" in doc(live)["error"]["message"]
    unrecorded = metadata()
    del unrecorded["kubernetes_version"]
    partial = Harness(eks_block=team(unrecorded))
    result = partial.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 4 and "runs Kubernetes 1.35" in doc(result)["error"]["message"]
    assert recorded.posts() == [] and partial.posts() == []


def test_a_switched_off_or_unready_front_door_is_refused():
    off = Harness(eks_block=team(metadata(quota={"gpus": 0})))
    result = off.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 4 and "switched off (GPU quota 0)" in doc(result)["error"]["message"]
    unready = Harness(eks_block=team(metadata(ready=False)))
    result = unready.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 4 and "is not ready" in doc(result)["error"]["message"]
    assert off.posts() == [] and unready.posts() == []


@pytest.mark.parametrize("namespace", ["default", "kube-system", "osmo-workflows"])
def test_a_team_record_that_names_another_namespace_is_refused(namespace):
    harness = Harness(eks_block=team(metadata(namespace=namespace)))
    result = harness.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 2 and "is not an EDH job namespace" in doc(result)["error"]["message"]
    assert harness.posts() == []


def test_several_front_doors_need_cluster_or_a_team_default():
    second = metadata(cluster=OTHER)
    both = Harness(eks_block={"clusters": team(metadata(), second)["clusters"]})
    result = both.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 2 and "pass --cluster" in doc(result)["error"]["message"]
    chosen = Harness(eks_block=team(metadata(), second, default=OTHER))
    assert chosen.run("submit", "--entry", "gpu-check", "--yes", "--json").exit_code == 0
    assert chosen.posts()[0]["form"]["eks_cluster"] == OTHER


# =============================================================================================================
# submit: EDH's and the front door's answers
# =============================================================================================================

@pytest.mark.parametrize("key, code, words, hint", [
    ("guard_refused", 5, "refused the job: Job profile gpu-check needs 1 GPU(s)", "pai edh eks clusters"),
    ("quota_exceeded", 5, "the namespace quota is used up", "raise the front door's quota"),
    ("already_exists", 8, f"a job named {RUNNING} already exists", "Choose another --name"),
    ("namespace_missing", 4, "namespace edh-jobs does not exist", "applies edh-on-aws/eks"),
    ("rbac_denied", 5, "may not use namespace edh-jobs", "access entry"),
    ("cluster_unreachable", 5, "is unreachable", "cannot reach the cluster's API endpoint"),
    ("feature_denied", 3, "Feature not available", "CONTAINERS_MANAGEMENT_EKS"),
    ("scope_denied", 3, "Not authorized", "pai edh login"),
])
def test_edhs_refusals_map_to_clear_errors(key, code, words, hint):
    harness = Harness(routes={("POST", f"{API}/job"): error(key)})
    result = harness.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == code, result.output
    err = doc(result)["error"]
    assert words in err["message"] and hint in err["hint"], err
    assert "HTTPHeaderDict" not in err["message"] and "Request ID" not in err["message"]
    assert len(harness.posts()) == 1, "a submit is never retried"


def test_a_job_without_the_front_doors_shape_exits_5_with_a_cancel_hint():
    harness = Harness()
    harness.transport.created_shape = renamed(fixture("jobs_unshaped.json")["response"]["body"]["message"]
                                              ["6e1d2c3b-0000-4000-8000-0000000000d1"], "x", "y")
    result = harness.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 5
    err = doc(result)["error"]
    assert "without the front door's job shape" in err["message"] and "no nvidia.com/gpu limit" in err["message"]
    assert "service account default" in err["message"] and "no deadline" in err["message"]
    assert f"pai edh eks cancel {RUNNING} --cluster {CLUSTER} --yes" in err["hint"]
    assert doc(result)["data"]["verified"] is False


def test_an_empty_listing_after_the_submit_is_unknown_not_a_failure():
    harness = Harness(routes={("GET", f"{API}/jobs"): listing({})})
    result = harness.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert doc(result)["data"]["verified"] is None and doc(result)["data"]["uid"] is None
    assert any("not confirmed" in w for w in doc(result)["warnings"])


def test_a_lost_reply_is_looked_up_by_name_before_anyone_submits_again():
    def lost_after_create(call):
        harness.transport.created[call["form"]["job_name"]] = renamed(job_named(RUNNING), call["form"]["job_name"],
                                                                      "6e1d2c3b-0000-4000-8000-0000000000ee")
        return EdhTimeoutError(None, "EDH did not answer within 30 s")

    harness = Harness()
    harness.transport.routes[("POST", f"{API}/job")] = lost_after_create
    result = harness.run("submit", "--entry", "gpu-check", "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert any("reply was lost" in w for w in doc(result)["warnings"]) and doc(result)["data"]["verified"] is True
    gone = Harness(routes={("POST", f"{API}/job"): EdhTransportError(None, "connection to edh.example.com failed"),
                           ("GET", f"{API}/jobs"): listing({})})
    result = gone.run("submit", "--entry", "gpu-check", "--name", "jdoe-new-01", "--yes", "--json")
    assert result.exit_code == 7 and "may still have been submitted" in doc(result)["error"]["hint"]
    assert len(harness.posts()) == 1 and len(gone.posts()) == 1


# =============================================================================================================
# list and show
# =============================================================================================================

def test_list_parses_edhs_snake_case_jobs_and_derives_the_state(edh):
    result = edh.run("list", "--json")
    assert result.exit_code == 0, result.output
    jobs = {j["name"]: j for j in doc(result)["data"]["jobs"]}
    assert {n: j["state"] for n, j in jobs.items()} == {
        RUNNING: "Running", SUCCEEDED: "Succeeded", DEADLINE: "Failed", EXIT_1: "Failed", PENDING: "Pending",
        STARTING: "Starting"}
    assert jobs[DEADLINE]["reason"] == "DeadlineExceeded" and jobs[DEADLINE]["kind"] == "deadline"
    assert jobs[EXIT_1]["kind"] == "exit-code" and jobs[EXIT_1]["exit_code"] == 1
    assert jobs[SUCCEEDED]["exit_code"] == 0 and jobs[SUCCEEDED]["completed_at"] == "2026-12-18T08:32:05Z"
    run = jobs[RUNNING]
    shape = (run["gpus"], run["service_account"], run["pool"], run["deadline_seconds"])
    assert shape == (1, "pai-edh-job", "gpu", 1800)
    assert run["profile"] == "gpu-check" and run["owner"] == USER and run["cluster"] == CLUSTER
    assert run["created_at"] == "2026-12-18T09:12:05Z" and run["pod_ips"] == ["192.0.2.21"]
    assert "CHECKPOINT_PREFIX" in run["env_keys"]
    assert "edh-runs/gpu-check/" not in result.output, "environment values are never printed"
    assert list(jobs) == sorted(jobs, key=lambda n: jobs[n]["created_at"], reverse=True)
    [call] = edh.calls("GET", "jobs")
    assert call["params"] == {"cluster": CLUSTER, "namespace": "edh-jobs"}
    assert edh.calls("GET", "list_clusters") == [], "the team settings name a cluster for EDH's required parameter"


def test_list_asks_once_per_namespace_and_deduplicates_by_uid():
    second = metadata(cluster=OTHER, namespace="edh-jobs-b")
    harness = Harness(eks_block=team(metadata(), second, default=CLUSTER))
    result = harness.run("list", "--json")
    assert result.exit_code == 0, result.output
    assert sorted(c["params"]["namespace"] for c in harness.calls("GET", "jobs")) == ["edh-jobs", "edh-jobs-b"]
    names = [j["name"] for j in doc(result)["data"]["jobs"]]
    assert len(names) == len(set(names)) == 6, "EDH answered the same Jobs twice: listed once"


def test_list_without_team_settings_names_a_visible_cluster_for_edhs_parameter():
    harness = Harness(eks_block={})
    assert harness.run("list", "--json").exit_code == 0
    assert harness.calls("GET", "jobs")[0]["params"] == {"cluster": OTHER, "namespace": "edh-jobs"}
    none_visible = Harness(eks_block={}, routes={("GET", f"{API}/list_clusters"): listing([])})
    assert doc(none_visible.run("list", "--json"))["data"]["jobs"] == []
    assert none_visible.calls("GET", "jobs") == []


def test_list_filters_by_since_status_and_cluster(edh):
    def names(*args):
        return sorted(j["name"] for j in doc(edh.run("list", *args, "--json"))["data"]["jobs"])

    assert names("--since", "1h") == sorted([RUNNING, PENDING, STARTING])
    assert names("--status", "failed") == sorted([DEADLINE, EXIT_1])
    assert names("--cluster", OTHER) == []
    assert edh.run("list", "--since", "40d").exit_code == 2


def test_an_empty_listing_says_it_can_also_mean_unknown():
    harness = Harness(routes={("GET", f"{API}/jobs"): listing({})})
    result = harness.run("list")
    assert result.exit_code == 0 and "could not list a cluster" in result.stderr


def test_one_unreachable_visible_cluster_fails_the_listing_with_a_hint():
    harness = Harness(routes={("GET", f"{API}/jobs"): error("listing_unreachable")})
    result = harness.run("list", "--json")
    assert result.exit_code == 5 and "fails every EKS listing" in doc(result)["error"]["hint"]


def test_list_watch_polls_at_least_every_60_seconds_and_ctrl_c_exits_130(edh, monkeypatch):
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cmd_eks, "_sleep", sleep)
    result = edh.run("list", "--watch", "--interval", "5", "--json")
    assert result.exit_code == 130 and sleeps == [60, 60]
    lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 3 and lines[-1]["error"]["code"] == "interrupted"
    assert edh.deletes() == [], "Ctrl-C never cancels"


@pytest.mark.parametrize("status, pods, state", [
    ({"conditions": [{"type": "Complete", "status": "True"}]}, [], "Succeeded"),
    ({"conditions": [{"type": "SuccessCriteriaMet", "status": "True"}]}, [], "Succeeded"),
    ({"conditions": [{"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}]}, [], "Failed"),
    ({"conditions": [{"type": "FailureTarget", "status": "True", "reason": "DeadlineExceeded"}], "active": 1}, [],
     "Failed"),
    ({"conditions": [{"type": "Failed", "status": "False"}], "active": 1, "ready": 1}, ["192.0.2.9"], "Running"),
    ({"active": 1, "ready": 0}, ["192.0.2.9"], "Starting"),
    ({"active": 1, "ready": 0}, [], "Pending"),
    ({"active": 1}, ["192.0.2.9"], "Running"),
    ({"active": 0, "failed": 0}, [], "Pending"),
    ({}, [], "Pending"),
])
def test_derive_state(status, pods, state):
    assert eks.derive_state({"status": status, "pod_ips": pods})[0] == state
    assert eks.derive_state({"status": {}, "spec": {"suspend": True}})[:2] == ("Pending", "Suspended")


def test_show_prints_the_shape_conditions_and_the_pending_hint(edh):
    pending = edh.run("show", PENDING, "--json")
    assert pending.exit_code == 0, pending.output
    hints = doc(pending)["data"]["hints"]
    assert any(h.startswith("pending for 22m") and "GPU quota" in h for h in hints)
    running = doc(edh.run("show", RUNNING, "--json"))["data"]
    assert running["gpus"] == 1 and running["service_account"] == "pai-edh-job" and running["hints"] == []
    human = edh.run("show", DEADLINE)
    assert "DeadlineExceeded" in human.stdout and "pai-edh-job" in human.stdout
    assert "reached its deadline" in human.stderr


def test_show_unknown_or_invalid_job_names(edh):
    missing = edh.run("show", "jdoe-nothing-01", "--json")
    assert missing.exit_code == 4 and "removes finished jobs" in doc(missing)["error"]["hint"]
    assert edh.run("show", "Not.A.Name", "--json").exit_code == 2


# =============================================================================================================
# cancel
# =============================================================================================================

def test_cancel_deletes_with_edhs_form_fields_after_one_listing(edh):
    result = edh.run("cancel", RUNNING, "--yes", "--json")
    assert result.exit_code == 0, result.output
    [delete] = edh.deletes()
    assert delete["form"] == {"eks_cluster": CLUSTER, "job_name": RUNNING, "namespace": "edh-jobs"}
    assert delete["query"] == "" and doc(result)["data"]["cancelled"] is True
    assert [c["method"] for c in edh.transport.calls] == ["GET", "DELETE"]


def test_cancel_of_a_job_not_in_the_callers_listing_sends_no_delete(edh):
    result = edh.run("cancel", "someone-elses-job", "--yes", "--json")
    assert result.exit_code == 4 and edh.deletes() == []


def test_cancel_of_a_finished_job_sends_no_delete(edh):
    result = edh.run("cancel", SUCCEEDED, "--yes", "--json")
    assert result.exit_code == 0 and doc(result)["data"]["cancelled"] is False and edh.deletes() == []


def test_cancel_needs_a_confirmation(edh):
    result = edh.run("cancel", RUNNING, "--json")
    assert result.exit_code == 2 and edh.deletes() == []


def test_cancel_maps_not_found_and_a_bare_500_to_exit_4_by_the_listing_not_the_text():
    not_found = Harness(routes={("DELETE", f"{API}/job"): error("delete_not_found")})
    result = not_found.run("cancel", RUNNING, "--yes", "--json")
    assert result.exit_code == 4 and "no longer" in doc(result)["error"]["message"]

    bare = Harness()
    def gone_then_500(call):
        bare.transport.routes[("GET", f"{API}/jobs")] = listing({})
        return error("delete_not_owner")
    bare.transport.routes[("DELETE", f"{API}/job")] = gone_then_500
    result = bare.run("cancel", RUNNING, "--yes", "--json")
    assert result.exit_code == 4, result.output

    still_there = Harness(routes={("DELETE", f"{API}/job"): error("delete_not_owner")})
    result = still_there.run("cancel", RUNNING, "--yes", "--json")
    assert result.exit_code == 5 and "Internal Server Error" in doc(result)["error"]["message"]


# =============================================================================================================
# logs
# =============================================================================================================

def _with_log_group(**extra) -> dict:
    return team(metadata(log_group=LOG_GROUP, **extra))


def _event(stream: str, timestamp_ms: int, message: str, event_id: str) -> dict:
    return {"logStreamName": stream, "timestamp": timestamp_ms, "message": message, "eventId": event_id}


def test_logs_without_a_log_group_point_to_the_cluster_and_the_run_records(edh):
    result = edh.run("logs", RUNNING, "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["log_group"] is None and any("ships no job logs" in w for w in doc(result)["warnings"])
    steps = " ".join(data["how_to_view"])
    assert f"kubectl logs -n edh-jobs job/{RUNNING}" in steps and f"pai edh runs logs {RUNNING}" in steps


def test_logs_without_aws_credentials_print_the_console_link():
    harness = Harness(eks_block=_with_log_group())
    result = harness.run("logs", RUNNING, "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["log_group"] == LOG_GROUP and data["aws_credentials"] is False
    assert data["console_url"].startswith("https://eu-west-1.console.aws.amazon.com/cloudwatch/home?region=eu-west-1")
    assert any("logs:FilterLogEvents" in s for s in data["how_to_view"])


def test_print_link_never_creates_an_aws_session(monkeypatch):
    monkeypatch.setattr(eks, "aws_session", lambda settings, region: pytest.fail("no AWS session with --print-link"))
    result = Harness(eks_block=_with_log_group()).run("logs", RUNNING, "--print-link")
    assert result.exit_code == 0 and LOG_GROUP in result.stdout


def test_logs_read_only_the_streams_of_the_jobs_pods(monkeypatch):
    t = int(NOW.timestamp() * 1000)
    mine = f"kube.var.log.containers.{RUNNING}-x7k2p_edh-jobs_example-0123.log"
    events = [
        _event(mine, t + 1000, json.dumps({"log": "PAI_GPU_CHECK ok\n", "stream": "stdout"}), "1"),
        _event(f"kube.var.log.containers.{RUNNING}-extra-ab12c_edh-jobs_example-0456.log", t + 2000, "other job", "2"),
        _event(f"kube.var.log.containers.{PENDING}-zz9zz_edh-jobs_example-0789.log", t + 3000, "pending job", "3"),
        _event(mine, t + 4000, "done", "4"),
    ]
    logs = FakeLogs(events)
    monkeypatch.setattr(eks, "aws_session", lambda settings, region: FakeSession(logs=logs))
    result = Harness(eks_block=_with_log_group()).run("logs", RUNNING)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["PAI_GPU_CHECK ok", "done"]
    request = logs.requests[0]
    assert request["logGroupName"] == LOG_GROUP and request["startTime"] == t - 60_000
    assert "logStreamNamePrefix" not in request

    prefixed = FakeLogs(events)
    monkeypatch.setattr(eks, "aws_session", lambda settings, region: FakeSession(logs=prefixed))
    Harness(eks_block=_with_log_group(log_stream_prefix="kube.var.log.containers.")).run("logs", RUNNING)
    assert prefixed.requests[0]["logStreamNamePrefix"] == f"kube.var.log.containers.{RUNNING}-"


def test_logs_follow_ends_with_the_job_and_exits_10_when_it_failed(monkeypatch):
    t = int(NOW.timestamp() * 1000) - 2 * 3600 * 1000
    stream = f"kube.var.log.containers.{EXIT_1}-q8x2k_edh-jobs_example-0abc.log"
    logs = FakeLogs([_event(stream, t, "Traceback (most recent call last):", "a")])
    monkeypatch.setattr(eks, "aws_session", lambda settings, region: FakeSession(logs=logs))
    result = Harness(eks_block=_with_log_group()).run("logs", EXIT_1, "--follow", "--json")
    assert result.exit_code == 10
    lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert lines[0]["data"]["event"]["message"] == "Traceback (most recent call last):"
    assert lines[-1]["error"]["kind"] == "exit-code"


def test_logs_access_denied_exits_3_and_names_the_permission(monkeypatch):
    logs = FakeLogs(error=client_error("AccessDeniedException"))
    monkeypatch.setattr(eks, "aws_session", lambda settings, region: FakeSession(logs=logs))
    result = Harness(eks_block=_with_log_group()).run("logs", RUNNING, "--json")
    assert result.exit_code == 3 and "logs:FilterLogEvents" in doc(result)["error"]["hint"]


# =============================================================================================================
# images
# =============================================================================================================

def test_images_lists_the_profiles_repositories_without_query_parameters(edh):
    result = edh.run("images", "--json")
    assert result.exit_code == 0, result.output
    [call] = edh.calls("GET", ECR)
    assert call["query"] == "", "the image catalogue is always called without query parameters"
    rows = doc(result)["data"]["images"]
    assert {r["repository"] for r in rows} == {"physical-ai/isaac-lab", "physical-ai/cosmos3"}
    tagged = {(r["repository"], r["tag"]): r["profiles"] for r in rows}
    assert tagged[("physical-ai/isaac-lab", "3.0.0-run1")] == ["gpu-check", "isaac-lab-ppo"]
    assert tagged[("physical-ai/isaac-lab", "3.0.0-beta2-g1")] == []
    assert tagged[("physical-ai/cosmos3", "nano-run1")] == ["cosmos-debug"]
    every = doc(edh.run("images", "--all", "--json"))["data"]["images"]
    assert "other-team/tools" in {r["repository"] for r in every}
    human = edh.run("images")
    assert "physical-ai/isaac-lab" in human.stdout and REGISTRY not in human.stdout


# =============================================================================================================
# The interface `pai edh run` and `pai edh runs` call
# =============================================================================================================

def test_the_catalog_finds_this_module_with_the_interface_it_calls():
    assert cmd_run.eks_backend() is eks
    assert eks.EKS_INTERFACE == cmd_run.EKS_INTERFACE
    params = {name: list(inspect.signature(getattr(eks, name)).parameters) for name in eks.EKS_INTERFACE}
    assert params["entry_readiness"][:4] == ["client", "settings", "entries", "cluster"]
    assert params["build_job_form"][:10] == ["cluster", "namespace", "image", "job_name", "gpus", "cpu", "memory_gib",
                                             "args", "env", "command"]
    assert params["submit_job"] == ["client", "settings", "form"]
    assert params["list_jobs"] == ["client", "settings", "namespace"]
    assert params["cancel_job"][:5] == ["client", "settings", "cluster", "namespace", "name"]


def _entries(**changes):
    base = {"gpu-check": {"digest": "sha256:" + "a" * 64, "marker": "v1/1/aaaaaaaaaaaa", "gpus": 1, "pool": "gpu"},
            "isaac-lab-ppo": {"digest": "sha256:" + "b" * 64, "marker": "v1/1/bbbbbbbbbbbb", "gpus": 1, "pool": "gpu"},
            "arena-smoke": {"digest": "sha256:" + "c" * 64, "marker": "v1/1/cccccccccccc", "gpus": 1, "pool": "gpu"}}
    base.update(changes)
    return base


def test_entry_readiness_reports_each_entry_with_one_cluster_listing(edh):
    states = eks.entry_readiness(edh.client, edh.settings, _entries())
    assert [c["path"] for c in edh.transport.calls] == [f"{API}/list_clusters"]
    ready = states["gpu-check"]
    assert ready["state"] == "ready" and ready["cluster"] == CLUSTER and ready["clusters"] == [CLUSTER]
    assert ready["namespace"] == "edh-jobs" and ready["image"] == ISAAC and ready["instance_type"] == "g6e.4xlarge"
    assert ready["region"] == "eu-west-1" and ready["outputs_bucket"] == "physical-ai-dev-checkpoints-111122223333"
    assert states["arena-smoke"]["state"] == "not-deployed"
    assert eks.entry_readiness(edh.client, edh.settings, _entries(), cluster=OTHER)["gpu-check"]["state"] == \
        "not-deployed"
    hidden = eks.entry_readiness(edh.client, edh.settings, _entries(), cluster="absent-eks")
    assert hidden["gpu-check"]["state"] == "not-visible"


def test_entry_readiness_drift_disabled_gpus_and_hidden_clusters():
    marked = metadata()
    marked["profiles"]["gpu-check"]["marker"] = "v1/0/0000000000ab"
    drift = Harness(eks_block=team(marked))
    assert eks.entry_readiness(drift.client, drift.settings, _entries())["gpu-check"]["state"] == "ready (drift)"
    off = Harness(eks_block=team(metadata(quota={"gpus": 0})))
    assert eks.entry_readiness(off.client, off.settings, _entries())["gpu-check"]["state"] == "disabled"
    more = Harness()
    four = eks.entry_readiness(more.client, more.settings, _entries(**{"gpu-check": {"gpus": 4, "pool": "gpu"}}))
    assert four["gpu-check"]["state"] == "not-deployed" and "runs 1 GPU(s)" in four["gpu-check"]["reason"]
    hidden = Harness(routes={("GET", f"{API}/list_clusters"): listing([OTHER])})
    state = eks.entry_readiness(hidden.client, hidden.settings, _entries())["gpu-check"]
    assert state["state"] == "not-visible" and "visibility tag" in state["fix"]
    old = Harness(eks_block=team(metadata(kubernetes_version="1.35")))
    state = eks.entry_readiness(old.client, old.settings, _entries())["gpu-check"]
    assert state["state"] == "not-deployed" and "1.36 or later" in state["reason"]


def test_entry_readiness_makes_no_call_without_team_settings():
    harness = Harness(eks_block={})
    states = eks.entry_readiness(harness.client, harness.settings, _entries())
    assert {s["state"] for s in states.values()} == {"not-deployed"} and harness.transport.calls == []
    assert "pai edh init --refresh" in states["gpu-check"]["fix"]


def test_entry_readiness_lets_edhs_refusals_through_for_the_catalog_to_classify():
    harness = Harness(routes={("GET", f"{API}/list_clusters"): error("feature_denied")})
    with pytest.raises(EdhFeatureUnavailable):
        eks.entry_readiness(harness.client, harness.settings, _entries())


def test_build_job_form_matches_what_edh_reads():
    form = eks.build_job_form(cluster=CLUSTER, namespace="edh-jobs", image=ISAAC,
                              job_name="gpu-check-261218-091205-7f3a", gpus=1, cpu=None, memory_gib=None,
                              args=["bash", "-c", "nvidia-smi"],
                              env=[{"name": "PAI_RUN_ID", "value": "gpu-check-261218-091205-7f3a"}])
    assert set(form) == {"image_uri", "eks_cluster", "namespace", "job_name", "gpu", "envVars", "overrideArgs"}
    assert set(form) <= set(eks.FORM_FIELDS)
    assert json.loads(form["overrideArgs"]) == ["bash", "-c", "nvidia-smi"]
    assert eks.build_job_form(cluster=CLUSTER, namespace="edh-jobs", image=ISAAC, job_name="a1", gpus=1, cpu=0.5,
                              memory_gib=2.5, args=[], env=[])["cpu"] == "0.5"
    bad = [dict(namespace=""), dict(namespace="default"), dict(gpus=0), dict(job_name="a.b"), dict(image=""),
           dict(env=[{"name": "X", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}]),
           dict(env=[{"name": "API_KEY", "value": "x"}]), dict(cluster="not a cluster"), dict(args="ls")]
    for change in bad:
        kwargs = dict(cluster=CLUSTER, namespace="edh-jobs", image=ISAAC, job_name="a1", gpus=1, cpu=4, memory_gib=16,
                      args=[], env=[])
        kwargs.update(change)
        with pytest.raises(cmd_batch.BatchFailure) as refused:
            eks.build_job_form(**kwargs)
        assert refused.value.exit_code == 2, change


def test_submit_job_refuses_a_form_it_would_not_build(edh):
    good = eks.build_job_form(cluster=CLUSTER, namespace="edh-jobs", image=ISAAC, job_name="a1", gpus=1, cpu=4,
                              memory_gib=16, args=[], env=[])
    for change in ({"owner": "bob"}, {"on_behalf_of": "bob"}, {"namespace": "default"}, {"envVars": "not json"},
                   {"serviceAccountName": "default"}, {"extra": "1"}):
        with pytest.raises(cmd_batch.BatchFailure):
            eks.submit_job(edh.client, edh.settings, {**good, **change})
    assert edh.posts() == []


def test_submit_job_and_list_jobs_through_the_interface(edh):
    form = eks.build_job_form(cluster=CLUSTER, namespace="edh-jobs", image=ISAAC,
                              job_name="gpu-check-261218-091205-7f3a", gpus=1, cpu=4, memory_gib=16, args=[], env=[])
    result = eks.submit_job(edh.client, edh.settings, form)
    assert set(result) == {"name", "cluster", "namespace", "uid", "verified", "warnings"}
    assert result["verified"] is True and result["uid"] and result["warnings"] == []
    jobs = eks.list_jobs(edh.client, edh.settings, namespace="edh-jobs")
    required = {"name", "uid", "cluster", "namespace", "state", "reason", "created_at", "started_at", "completed_at",
                "owner"}
    assert all(required <= set(j) for j in jobs)
    from pai.edh import cmd_runs

    assert {j["state"] for j in jobs} <= set(cmd_runs._EKS_STATE), "the states pai edh runs knows"
    assert eks.list_jobs(Harness(routes={("GET", f"{API}/jobs"): listing({})}).client, edh.settings) == []


def test_cancel_job_through_the_interface_looks_up_the_callers_job_first(edh):
    with pytest.raises(cmd_batch.BatchFailure) as missing:
        eks.cancel_job(edh.client, edh.settings, cluster=CLUSTER, namespace="edh-jobs", name="someone-elses-job")
    assert missing.value.exit_code == 4 and edh.deletes() == []
    eks.cancel_job(edh.client, edh.settings, cluster=CLUSTER, namespace="edh-jobs", name=RUNNING)
    assert edh.deletes()[0]["form"]["job_name"] == RUNNING


def test_a_catalog_run_reaches_edh_through_this_backend(monkeypatch):
    """`pai edh run gpu-check --backend eks` with the repository's catalog lock: readiness, form and submit go
    through this module; EDH sees one cluster listing, one POST and one verifying listing."""
    lock = json.loads((REPO / "edh-on-aws" / "catalog" / "catalog.lock.json").read_text())
    monkeypatch.setattr(cmd_run, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(cmd_run, "_now", lambda: NOW)
    monkeypatch.setattr(cmd_run, "_random_hex", lambda: "7f3a")
    monkeypatch.setattr(cmd_run, "checkout_state", lambda: ("0123456789ab", False))
    monkeypatch.setattr(cmd_run, "local_module", lambda: None)
    monkeypatch.setattr(cmd_run, "price_quote", lambda instance_type, region, settings, client, reasons=None:
                        pricing.PriceQuote(3.00424, "aws-price-list", instance_type, region))
    harness = Harness()
    harness.transport.routes.update({
        ("GET", "/api/containers/batch/job_definition"): listing([]),
        ("GET", "/api/containers/batch/job_queue"): listing([]),
    })
    result = CliRunner().invoke(cmd_run.run_group, ["gpu-check", "--backend", "eks", "--yes", "--json"],
                                obj={"settings": harness.settings, "client": harness.client, "catalog_lock": lock})
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["backend"] == "eks" and data["verified"] is True and data["cluster"] == CLUSTER
    [post] = harness.posts()
    form = post["form"]
    assert form["job_name"] == data["run_id"] == "gpu-check-261218-091205-7f3a"
    assert form["image_uri"] == ISAAC and form["namespace"] == "edh-jobs" and form["gpu"] == "1"
    assert [e["name"] for e in json.loads(form["envVars"])][:4] == ["PAI_RUN_ID", "PAI_RUN_META", "PAI_EDH_PROFILE",
                                                                   "PAI_EDH_TIMEOUT_SECONDS"]
    assert "instance_type" not in form and harness.calls("GET", "list_clusters")[0]["query"] == ""


def test_team_record_keeps_only_what_the_cli_reads():
    record = eks.team_record(metadata())
    assert record["namespace"] == "edh-jobs" and record["kubernetesVersion"] == "1.36" and record["ready"] is True
    assert record["profiles"]["gpu-check"]["image"] == ISAAC and record["profiles"]["gpu-check"]["maxRuntimeS"] == 1800
    assert record["pools"] == {"gpu": {"instanceTypes": ["g6e.4xlarge", "g7.4xlarge"], "gpusPerNode": 1, "maxNodes": 2}}
    assert "job_role_arn" not in json.dumps(record) and "jobRoleArn" not in json.dumps(record)
    assert "writePrefix" not in json.dumps(record)
    block = eks.team_block([metadata(), metadata(cluster=OTHER)])
    assert "defaultCluster" not in block and sorted(block["clusters"]) == [OTHER, CLUSTER]
    assert eks.team_block([metadata()])["defaultCluster"] == CLUSTER
    # camelCase and snake_case records read the same.
    camel = eks.team_settings(types.SimpleNamespace(eks=block)).clusters[CLUSTER]
    snake = eks.team_settings(types.SimpleNamespace(eks={"clusters": {CLUSTER: metadata()}})).clusters[CLUSTER]
    assert camel.profiles["gpu-check"] == snake.profiles["gpu-check"]
    assert (camel.namespace, camel.kubernetes_version, camel.pools) == (snake.namespace, snake.kubernetes_version,
                                                                         snake.pools)


def test_required_scopes_name_exactly_the_eks_and_ecr_paths():
    used = {(m, p) for endpoints in cmd_eks.REQUIRED_SCOPES.values() for m, p in endpoints}
    assert used == {("GET", f"{API}/list_clusters"), ("GET", f"{API}/jobs"), ("POST", f"{API}/job"),
                    ("DELETE", f"{API}/job"), ("GET", ECR)}
    assert ("GET", f"{API}/job") not in used, "the single-job read is never used"


def test_the_pai_edh_group_registers_the_eks_commands():
    import click

    from pai.commands import edh as edh_command

    edh_command.register(click.Group("pai"))
    group = edh_command.edh_group
    assert {"clusters", "submit", "list", "show", "logs", "cancel", "images"} <= set(group.commands["eks"].commands)


# =============================================================================================================
# The doctor's token-only checks
# =============================================================================================================

def _doctor(harness: Harness, allows=None) -> dict:
    """``eks_backend.doctor_findings`` with a cached GET like the doctor's, keyed by check."""
    cache: dict = {}

    def get(path, params=None):
        key = (path, json.dumps(params or {}, sort_keys=True))
        if key not in cache:
            try:
                cache[key] = (harness.client.request("GET", path, params=params), None)
            except Exception as exc:  # noqa: BLE001 - every failure becomes a finding
                cache[key] = (None, exc)
        return cache[key]

    found = eks.doctor_findings(get, harness.settings, user=harness.settings.user, allows=allows)
    assert all(f["status"] in ("pass", "warn", "fail", "skip") for f in found)
    return {f["key"]: f for f in found}


def test_doctor_findings_pass_for_a_healthy_front_door():
    healthy = Harness(routes={("GET", f"{API}/list_clusters"): listing([CLUSTER])})
    found = _doctor(healthy)
    assert {k: f["status"] for k, f in found.items()} == {
        "eks.namespace": "pass", "eks.user-label": "pass", "eks.access": "pass", "eks.clusters": "pass",
        "eks.version": "pass", "eks.reach": "pass"}
    assert [c["path"] for c in healthy.transport.calls] == [f"{API}/list_clusters", f"{API}/jobs"]
    assert "does not prove the namespace role" in found["eks.reach"]["message"]


def test_doctor_findings_fail_for_what_breaks_isolation_or_submissions():
    mixed = _doctor(Harness())
    assert mixed["eks.clusters"]["status"] == "fail" and OTHER in mixed["eks.clusters"]["message"]
    assert "visibility tag" in mixed["eks.clusters"]["remediation"]
    assert _doctor(Harness(user="jdoe."))["eks.user-label"]["status"] == "fail"
    assert _doctor(Harness(eks_block=team(metadata(kubernetes_version="1.35"))))["eks.version"]["status"] == "fail"
    assert _doctor(Harness(eks_block=team(metadata(namespace="default"))))["eks.namespace"]["status"] == "fail"
    unreachable = _doctor(Harness(routes={("GET", f"{API}/jobs"): error("listing_unreachable")}))
    assert unreachable["eks.reach"]["status"] == "fail" and "every listing" in unreachable["eks.reach"]["remediation"]
    denied = _doctor(Harness(routes={("GET", f"{API}/list_clusters"): error("feature_denied")}))
    assert denied["eks.access"]["status"] == "fail"
    assert "CONTAINERS_MANAGEMENT_EKS" in denied["eks.access"]["remediation"]


def test_doctor_findings_ask_nothing_the_token_may_not_call_and_skip_without_a_front_door():
    harness = Harness()
    old_token = _doctor(harness, allows=lambda method, path: not path.startswith(API))
    assert old_token["eks.access"]["status"] == "warn" and "pai edh login" in old_token["eks.access"]["remediation"]
    assert harness.transport.calls == [], "nothing is asked that the token's scope does not allow"
    nothing = _doctor(Harness(eks_block={}, routes={("GET", f"{API}/list_clusters"): listing([])}))
    assert nothing == {"eks.access": nothing["eks.access"], "eks.clusters": nothing["eks.clusters"]}
    assert nothing["eks.clusters"]["status"] == "skip"
    # A new laptop without the team's EKS settings: a warning that says how to get them, never "remove the tag".
    fresh = _doctor(Harness(eks_block={}, routes={("GET", f"{API}/list_clusters"): listing([CLUSTER])}))
    assert fresh["eks.clusters"]["status"] == "warn" and CLUSTER in fresh["eks.clusters"]["message"]
    assert "pai edh init --refresh" in fresh["eks.clusters"]["remediation"]
    assert "visibility tag" not in fresh["eks.clusters"]["remediation"]
    off = _doctor(Harness(eks_block={}, routes={("GET", f"{API}/list_clusters"): error("feature_denied")}))
    assert off["eks.access"]["status"] == "skip", "a team without a front door is not failed for the EKS flag"
