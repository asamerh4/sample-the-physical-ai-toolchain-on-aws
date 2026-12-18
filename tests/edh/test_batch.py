"""Tests for `pai edh batch` (pai/edh/cmd_batch.py) and the Batch front-door Terraform.

The CLI tests run offline. The real ``EdhClient`` talks to a fake transport that replays the fixtures in
``fixtures/i3``: ``live_*`` were captured from an EDH 26.11.0 cluster (GET only) and sanitized,
``front_door_*`` describe the resources ``edh-on-aws/infra/batch_front_door.tf`` creates. Both directions are
covered: the signed-in user's calls go out exactly as EDH expects; resources EDH does not list, other users' jobs,
secret-like input, missing confirmations and expired or denied tokens are refused, and nothing is sent.
"""

from __future__ import annotations

import copy
import json
import pathlib
import re
import subprocess
import sys
import urllib.parse

import pytest
from click.testing import CliRunner

from pai.edh import cmd_batch
from pai.edh.client import EdhClient, EdhTransportError
from pai.edh.config import EdhSettings
from pai.edh.credentials import TokenStore

HERE = pathlib.Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures" / "i3"
REPO = HERE.parents[1]
TF = REPO / "edh-on-aws" / "infra"

TOKEN = "edh_" + "T" * 48
USER = "jdoe"
API = "/api/containers/batch"
RUNNING = "6f1c2a3b-0000-4000-8000-0000000000a1"
SUCCEEDED = "6f1c2a3b-0000-4000-8000-0000000000a2"
RUNNABLE = "6f1c2a3b-0000-4000-8000-0000000000a3"
SUBMITTED = "6f1c2a3b-0000-4000-8000-0000000000b1"
SOMEONE_ELSES = "0b5e7d1a-0000-4000-8000-0000000000f9"
ISAAC = "pai-dev-isaac-lab-smoke"
ISAAC_ARN = "arn:aws:batch:us-east-1:111122223333:job-definition/pai-dev-isaac-lab-smoke"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def reply(name: str) -> dict:
    return copy.deepcopy(fixture(name)["response"])


def errors(key: str) -> dict:
    return copy.deepcopy(fixture("errors.json")[key])


def listing(items: list) -> dict:
    return {"status": 200, "content_type": "application/json", "body": {"message": items, "success": True}}


class FakeTransport:
    """Replays fixture responses and records every request; no sockets."""

    def __init__(self, routes: dict):
        self.routes = dict(routes)
        self.calls: list[dict] = []

    def send(self, method, target, headers, body, timeout, max_bytes=None):
        parts = urllib.parse.urlsplit(target)
        call = {"method": method, "path": parts.path, "params": dict(urllib.parse.parse_qsl(parts.query)),
                "form": dict(urllib.parse.parse_qsl(body.decode())) if body else {}, "headers": dict(headers)}
        self.calls.append(call)
        route = self.routes.get((method, parts.path))
        if route is None:
            return 404, {"Content-Type": "text/plain"}, b"Not Found"
        response = route(call) if callable(route) else route
        if isinstance(response, BaseException):
            raise response
        return (response["status"], {"Content-Type": response.get("content_type", "application/json")},
                json.dumps(response["body"]).encode())


def definitions_route(call):
    """EDH's job_definition endpoint: visible ACTIVE revisions, filtered by name when one is given."""
    items = reply("front_door_job_definition.json")["body"]["message"]
    name = call["params"].get("job_definition")
    return listing([d for d in items if not name or d["jobDefinitionName"] == name])


def jobs_route(call):
    """EDH's jobs endpoint: the caller's jobs, optionally of one queue or status."""
    items = reply("front_door_jobs.json")["body"]["message"]
    queue, status = call["params"].get("job_queue"), call["params"].get("job_status")
    if queue:
        items = [j for j in items if queue in (j["jobQueueName"], j["jobQueue"])]
    if status:
        items = [j for j in items if j["status"] == status]
    return listing(items)


def default_routes() -> dict:
    return {
        ("GET", f"{API}/job_queue"): reply("front_door_job_queue.json"),
        ("GET", f"{API}/job_definition"): definitions_route,
        ("GET", f"{API}/jobs"): jobs_route,
        ("POST", f"{API}/job"): reply("submit_ok.json"),
        ("DELETE", f"{API}/job"): errors("cancel_ok"),
    }


class Harness:
    def __init__(self, user: str = USER, batch: dict | None = None):
        self.settings = EdhSettings(cluster_id="edh-demo", endpoint="https://edh.example.com", user=user,
                                    region="us-east-1", batch=batch)
        self.transport = FakeTransport(default_routes())
        store = TokenStore(self.settings, layers=("env",), environ={"PAI_EDH_TOKEN": TOKEN, "PAI_EDH_USER": user})
        self.client = EdhClient(self.settings, store=store, transport=self.transport, sleep=lambda _s: None)

    def run(self, *args, input=None):
        return CliRunner().invoke(cmd_batch.batch, list(args), input=input,
                                  obj={"settings": self.settings, "client": self.client})

    def calls(self, method: str, suffix: str) -> list[dict]:
        return [c for c in self.transport.calls if c["method"] == method and c["path"] == f"{API}/{suffix}"]


def doc(result) -> dict:
    """The single JSON document on stdout."""
    return json.loads(result.stdout)


@pytest.fixture
def edh(monkeypatch):
    # Default: no AWS credentials (the common case on a desktop without a per-user AWS identity).
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(cmd_batch, "hourly_price_usd", lambda *args, **kwargs: None)
    return Harness()


# --- live shapes ------------------------------------------------------------------------------------------


def test_live_listing_shapes_project_cleanly():
    queues = fixture("live_job_queue.json")["response"]["body"]["message"]
    definitions = fixture("live_job_definition.json")["response"]["body"]["message"]
    settings = EdhSettings(cluster_id="edh-demo", endpoint=None, user=USER)
    q = cmd_batch.queue_view(queues[0], settings)
    assert q["name"] == "edh-demo-default-queue" and q["type"] == "ECS_FARGATE" and q["status"] == "VALID"
    assert q["compute_environments"] == ["edh-demo-default-fargate-environment"] and q["pai"] is False
    d = cmd_batch.definition_view(definitions[0], settings)
    assert (d["name"], d["revision"], d["platform"], d["timeout_seconds"]) == (
        "edh-demo-default-hello-world", 1, "FARGATE", None)
    assert d["vcpus"] == 0.25 and d["memory_mib"] == 512 and d["gpus"] == 0 and d["multinode"] is False
    assert fixture("live_jobs_empty.json")["response"]["body"] == {"message": [], "success": True}
    assert fixture("live_job_definition_unknown.json")["response"]["body"]["message"] == []
    not_found = fixture("live_job_not_found.json")["response"]
    assert not_found["status"] == 500 and "not found" in not_found["body"]["message"]


def test_fixtures_hold_placeholders_only():
    allowed = {"111122223333", "000000000000"}
    for path in FIXTURES.glob("*.json"):
        text = path.read_text()
        assert not [n for n in re.findall(r"\b\d{12}\b", text) if n not in allowed], path.name
        assert "amazonaws.com" not in text, path.name
        assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text), path.name
        owners = set(re.findall(r'"edh:JobOwner": "([^"]+)"', text))
        assert owners <= {"jdoe"}, path.name
        assert TOKEN not in text and not re.search(r"edh_[A-Za-z0-9]{20,}", text), path.name


# --- queues and definitions ------------------------------------------------------------------------------


def test_queues_lists_pai_and_edh_queues(edh):
    result = edh.run("queues", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)
    assert data["schema"] == "pai.edh/v1" and data["command"] == "batch.queues" and data["ok"] is True
    by_name = {q["name"]: q for q in data["data"]["queues"]}
    assert by_name["pai-dev-gpu"]["pai"] is True
    assert by_name["pai-dev-gpu"]["compute_environments"] == ["physical-ai-dev-rl-compute"]
    assert by_name["edh-demo-default-queue"]["pai"] is False
    sent = edh.calls("GET", "job_queue")[0]
    assert sent["headers"]["Accept-Language"] == "en"


def test_queues_warns_about_fair_share_queues(edh):
    queues = reply("front_door_job_queue.json")
    queues["body"]["message"][0]["schedulingPolicyArn"] = "arn:aws:batch:us-east-1:111122223333:scheduling-policy/fs"
    edh.transport.routes[("GET", f"{API}/job_queue")] = queues
    data = doc(edh.run("queues", "--json"))
    assert any("scheduling policy" in w for w in data["warnings"])


def test_definitions_show_latest_revision_and_flag_problems(edh):
    result = edh.run("definitions", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)
    revisions = {(d["name"], d["revision"]) for d in data["data"]["definitions"]}
    assert (ISAAC, 2) in revisions and (ISAAC, 1) not in revisions
    isaac = next(d for d in data["data"]["definitions"] if d["name"] == ISAAC)
    assert (isaac["gpus"], isaac["instance_type"], isaac["default_queue"], isaac["workload"]) == (
        1, "g6e.4xlarge", "pai-dev-gpu", "isaac-lab")
    assert any("multi-node" in w for w in data["warnings"])
    assert any("edh-demo-default-hello-world has no timeout" in w for w in data["warnings"])
    every = doc(edh.run("definitions", "--all-revisions", "--json"))["data"]["definitions"]
    assert {(ISAAC, 1), (ISAAC, 2)} <= {(d["name"], d["revision"]) for d in every}


def test_human_tables_show_no_account_ids(edh):
    for args in (("queues",), ("definitions",), ("list",)):
        result = edh.run(*args)
        assert result.exit_code == 0, result.output
        assert "111122223333" not in result.stdout and "arn:aws" not in result.stdout
    assert "isaac-lab@sha256:" in edh.run("definitions").stdout


# --- submit: the allowed path ----------------------------------------------------------------------------


def test_submit_sends_revision_arn_timeout_and_nothing_else(edh):
    result = edh.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert result.exit_code == 0, result.output
    posts = edh.calls("POST", "job")
    assert len(posts) == 1
    form = posts[0]["form"]
    assert form["job_definition"] == f"{ISAAC_ARN}:2"            # the highest ACTIVE revision, by revision ARN
    assert form["job_queue"] == "pai-dev-gpu"                    # the definition's pai:queue tag
    assert form["execution_timeout"] == "3600"                   # the definition's own timeout, always sent
    assert re.fullmatch(r"pai-dev-isaac-lab-smoke-jdoe-\d{14}", form["job_name"])
    assert set(form) == {"job_name", "job_definition", "job_queue", "execution_timeout"}
    assert not cmd_batch.NEVER_SENT & set(form)
    assert posts[0]["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    data = doc(result)["data"]
    assert data["job_id"] == SUBMITTED and data["definition"] == f"{ISAAC}:2" and data["owner"] == USER
    assert data["next_steps"][1] == f"pai edh batch logs {SUBMITTED} --follow"
    # Visibility was checked first: the definition by name, then the queues.
    assert [c["path"].rsplit("/", 1)[-1] for c in edh.transport.calls] == ["job_definition", "job_queue", "job"]
    assert edh.calls("GET", "job_definition")[0]["params"] == {"status": "ACTIVE", "job_definition": ISAAC}


def test_submit_never_sends_an_owner_or_the_token_in_the_form(edh):
    edh.run("submit", "--definition", ISAAC, "--env", "MAX_ITERATIONS=20", "--yes", "--json")
    form = edh.calls("POST", "job")[0]["form"]
    assert "on_behalf_of" not in form and "owner" not in form and "user" not in form
    assert TOKEN not in json.dumps(form)


def test_submit_specific_revision_and_options(edh):
    dep = "11111111-2222-4333-8444-5555555555aa"
    result = edh.run("submit", "--definition", f"{ISAAC}:1", "--name", "smoke_1", "--env", "MAX_ITERATIONS=20",
                     "--env", "TASK=Isaac-Velocity-Rough-G1-v0", "--gpus", "1", "--timeout", "45m",
                     "--command", "batch-train --extra 'a b'", "--array-size", "4", "--depends-on", dep,
                     "--depends-on", dep, "--yes", "--json")
    assert result.exit_code == 0, result.output
    form = edh.calls("POST", "job")[0]["form"]
    assert form["job_definition"] == f"{ISAAC_ARN}:1"
    assert form["job_name"] == "smoke_1" and form["execution_timeout"] == "2700"
    assert json.loads(form["envVars"]) == [{"name": "MAX_ITERATIONS", "value": "20"},
                                           {"name": "TASK", "value": "Isaac-Velocity-Rough-G1-v0"}]
    assert json.loads(form["consumableResources"]) == [{"type": "GPU", "value": "1"}]   # a string, as EDH needs
    assert json.loads(form["overrideCommands"]) == ["batch-train", "--extra", "a b"]
    assert form["array_size"] == "4" and form["job_dependencies"] == dep
    warnings = doc(result)["warnings"]
    assert any("replaces the definition's command" in w for w in warnings)
    assert any("array job" in w for w in warnings)


def test_submit_uses_configured_default_queue_when_the_definition_has_none(edh):
    defs = reply("front_door_job_definition.json")
    for d in defs["body"]["message"]:
        d.get("tags", {}).pop("pai:queue", None)
    queues = reply("front_door_job_queue.json")
    second = copy.deepcopy(queues["body"]["message"][0])
    second.update(jobQueueName="pai-dev-gpu2", jobQueueArn="arn:aws:batch:us-east-1:111122223333:job-queue/pai-dev-gpu2")
    queues["body"]["message"].append(second)
    edh.transport.routes[("GET", f"{API}/job_definition")] = lambda call: listing(
        [d for d in defs["body"]["message"] if d["jobDefinitionName"] == call["params"].get("job_definition")])
    edh.transport.routes[("GET", f"{API}/job_queue")] = queues
    ambiguous = edh.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert ambiguous.exit_code == 2 and "pass --queue" in doc(ambiguous)["error"]["message"]
    configured = Harness(batch={"default_queue": "pai-dev-gpu2"})
    configured.transport.routes.update(edh.transport.routes)
    result = configured.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert configured.calls("POST", "job")[0]["form"]["job_queue"] == "pai-dev-gpu2"


def test_submit_default_name_is_sanitized_for_dotted_user_names(monkeypatch):
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(cmd_batch, "hourly_price_usd", lambda *args, **kwargs: None)
    harness = Harness(user="j.doe")
    assert harness.run("submit", "--definition", ISAAC, "--yes", "--json").exit_code == 0
    name = harness.calls("POST", "job")[0]["form"]["job_name"]
    assert re.fullmatch(r"pai-dev-isaac-lab-smoke-j-doe-\d{14}", name)
    assert len(cmd_batch.default_job_name("x" * 200, "j.doe")) == 128


def test_submit_shows_the_price_and_the_cap(edh, monkeypatch):
    monkeypatch.setattr(cmd_batch, "hourly_price_usd", lambda instance_type, region, settings, **kwargs: 3.00424)
    result = edh.run("submit", "--definition", ISAAC, "--yes")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == SUBMITTED                     # the job id alone on stdout, for scripts
    assert "$3.00/h" in result.stderr and "$3.00 if it runs to the timeout" in result.stderr
    price = doc(edh.run("submit", "--definition", ISAAC, "--array-size", "2", "--yes", "--json"))["data"]["price"]
    assert price["amount"] == pytest.approx(3.00424) and price["currency"] == "USD" and price["max_amount"] == 6.01


REAL_HOURLY_PRICE = cmd_batch.hourly_price_usd  # the edh fixture stubs it


def test_submit_without_aws_credentials_prices_through_edh(edh, monkeypatch):
    # The edh fixture has no AWS credentials, so the price comes from EDH's pricing endpoint with the token.
    monkeypatch.setattr(cmd_batch, "hourly_price_usd", REAL_HOURLY_PRICE)
    cases = json.loads((HERE / "fixtures" / "c3" / "edh_pricing.json").read_text())["cases"]
    for case in ("specs_ok", "pricing_ok"):
        request, response = cases[case]["request"], cases[case]["response"]
        edh.transport.routes[(request["method"], request["path"])] = copy.deepcopy(response)
    result = edh.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert result.exit_code == 0, result.output
    price = doc(result)["data"]["price"]
    assert price["amount"] == pytest.approx(3.00424) and price["currency"] == "USD"
    [asked] = [c for c in edh.transport.calls if c["path"] == "/api/cost_management/pricing"]
    assert asked["method"] == "GET" and asked["params"] == {"instance_type": "g6e.4xlarge", "vcpus": "16",
                                                            "wall_time": "01:00:00"}
    assert asked["headers"]["X-Edh-User"] == USER, "priced with the user's own token"
    assert not any("no price" in w for w in doc(result)["warnings"])


def test_submit_on_the_edh_default_queue_with_an_explicit_timeout(edh):
    defs = reply("front_door_job_definition.json")
    edh.transport.routes[("GET", f"{API}/job_definition")] = lambda call: listing(
        [d for d in defs["body"]["message"] if d["jobDefinitionName"] == call["params"].get("job_definition")])
    no_timeout = edh.run("submit", "--definition", "edh-demo-default-hello-world", "--queue",
                         "edh-demo-default-queue", "--yes", "--json")
    assert no_timeout.exit_code == 2 and "pass --timeout" in doc(no_timeout)["error"]["message"]
    wrong_platform = edh.run("submit", "--definition", "edh-demo-default-hello-world", "--queue", "pai-dev-gpu",
                             "--timeout", "5m", "--yes", "--json")
    assert wrong_platform.exit_code == 2 and "FARGATE" in doc(wrong_platform)["error"]["message"]
    ok = edh.run("submit", "--definition", "edh-demo-default-hello-world", "--queue", "edh-demo-default-queue",
                 "--timeout", "5m", "--yes", "--json")
    assert ok.exit_code == 0, ok.output
    form = edh.calls("POST", "job")[-1]["form"]
    assert form["execution_timeout"] == "300" and form["job_queue"] == "edh-demo-default-queue"
    assert any("not a PAI front-door definition" in w for w in doc(ok)["warnings"])


def test_submit_interactive_confirmation(edh, monkeypatch):
    monkeypatch.setattr(cmd_batch, "_interactive", lambda: True)
    declined = edh.run("submit", "--definition", ISAAC, input="n\n")
    assert declined.exit_code == 1 and not edh.calls("POST", "job")
    accepted = edh.run("submit", "--definition", ISAAC, input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert len(edh.calls("POST", "job")) == 1


# --- submit: refusals (nothing is sent) -------------------------------------------------------------------


@pytest.mark.parametrize("args, code, text", [
    (("--definition", "pai-dev-unknown-smoke"), 4, "no ACTIVE revision visible"),
    (("--definition", f"{ISAAC}:7"), 4, "revision 7"),
    (("--definition", "bad name!"), 2, "NAME or NAME:REVISION"),
    (("--definition", ISAAC, "--queue", "edh-other-queue"), 4, "not visible"),
    (("--definition", "pai-dev-isaac-lab-mnp"), 2, "multi-node"),
    (("--definition", ISAAC, "--env", "HF_TOKEN=abc"), 2, "looks like a secret"),
    (("--definition", ISAAC, "--env", "NOTE=hf_" + "x" * 30), 2, "looks like a secret"),
    (("--definition", ISAAC, "--env", "AWS_BATCH_JOB_ID=1"), 2, "reserved"),
    (("--definition", ISAAC, "--env", "NOVALUE"), 2, "NAME=VALUE"),
    (("--definition", ISAAC, "--env", "TASK=a", "--env", "TASK=b"), 2, "twice"),
    (("--definition", ISAAC, "--gpus", "2"), 2, "exceeds"),
    (("--definition", ISAAC, "--gpus", "0"), 2, "at least 1"),
    (("--definition", ISAAC, "--timeout", "30s"), 2, "at least 60"),
    (("--definition", ISAAC, "--timeout", "soon"), 2, "not a duration"),
    (("--definition", ISAAC, "--array-size", "1"), 2, "between 2 and 10000"),
    (("--definition", ISAAC, "--depends-on", "job-1"), 2, "not an AWS Batch job id"),
    (("--definition", ISAAC, "--name", "-bad"), 2, "--name"),
    (("--definition", ISAAC, "--command", ""), 2, "empty"),
])
def test_submit_refusals_send_nothing(edh, args, code, text):
    result = edh.run("submit", *args, "--yes", "--json")
    assert result.exit_code == code, result.output
    assert text in doc(result)["error"]["message"]
    assert not edh.calls("POST", "job")


def _catalog_definitions():
    """The fixture definitions as the job catalog renders them: with the PAI_CATALOG constant."""
    defs = reply("front_door_job_definition.json")
    for d in defs["body"]["message"]:
        if d["jobDefinitionName"] == ISAAC:
            d["containerProperties"]["environment"].append({"name": "PAI_CATALOG", "value": "v1/1/0123456789ab"})
    return defs


def test_catalog_definitions_keep_checkpoint_prefix_under_their_outputs_folder(edh):
    defs = _catalog_definitions()
    edh.transport.routes[("GET", f"{API}/job_definition")] = lambda call: listing(
        [d for d in defs["body"]["message"] if d["jobDefinitionName"] == call["params"].get("job_definition")])
    elsewhere = edh.run("submit", "--definition", ISAAC, "--env", "CHECKPOINT_PREFIX=other/run1", "--yes", "--json")
    assert elsewhere.exit_code == 2 and "edh-runs/isaac-lab/" in doc(elsewhere)["error"]["message"]
    inside = edh.run("submit", "--definition", ISAAC, "--env", "CHECKPOINT_PREFIX=edh-runs/isaac-lab/run1",
                     "--yes", "--json")
    assert inside.exit_code == 0, inside.output
    assert any("is a catalog entry" in w for w in doc(inside)["warnings"])
    assert len(edh.calls("POST", "job")) == 1


def test_catalog_definitions_refuse_command_overrides_unless_the_lock_allows_them(edh):
    defs = _catalog_definitions()
    edh.transport.routes[("GET", f"{API}/job_definition")] = lambda call: listing(
        [d for d in defs["body"]["message"] if d["jobDefinitionName"] == call["params"].get("job_definition")])
    # No readable lock here: the command policy cannot be checked, so the override is refused (fail closed).
    harness = Harness()
    harness.transport.routes.update(edh.transport.routes)
    obj = {"settings": harness.settings, "client": harness.client, "catalog_lock": "/nonexistent/catalog.lock.json"}
    result = CliRunner().invoke(cmd_batch.batch, ["submit", "--definition", ISAAC, "--command", "batch-train",
                                                  "--yes", "--json"], obj=obj)
    assert result.exit_code == 2 and "--command is refused" in doc(result)["error"]["message"]
    assert not harness.calls("POST", "job")
    # A definition that is not a catalog entry keeps today's behaviour (a warning).
    plain = edh.run("submit", "--definition", "pai-dev-gr00t-smoke", "--command", "batch-train", "--yes", "--json")
    assert plain.exit_code == 0, plain.output


def test_submit_refuses_a_definition_listed_without_its_revision_arn(edh):
    defs = reply("front_door_job_definition.json")
    for d in defs["body"]["message"]:
        d["jobDefinitionArn"] = d["jobDefinitionArn"].rsplit(":", 1)[0]
    edh.transport.routes[("GET", f"{API}/job_definition")] = lambda call: listing(
        [d for d in defs["body"]["message"] if d["jobDefinitionName"] == call["params"].get("job_definition")])
    result = edh.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert result.exit_code == 4 and "bare name" in doc(result)["error"]["message"]
    assert not edh.calls("POST", "job")


def test_submit_refuses_fair_share_queues(edh):
    queues = reply("front_door_job_queue.json")
    queues["body"]["message"][0]["schedulingPolicyArn"] = "arn:aws:batch:us-east-1:111122223333:scheduling-policy/fs"
    edh.transport.routes[("GET", f"{API}/job_queue")] = queues
    result = edh.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert result.exit_code == 2 and "share identifier" in doc(result)["error"]["message"]
    assert not edh.calls("POST", "job")


def test_submit_needs_yes_without_a_terminal(edh):
    result = edh.run("submit", "--definition", ISAAC)
    assert result.exit_code == 2 and "--yes" in result.stderr
    assert not edh.calls("POST", "job")
    assert edh.run("submit", "--definition", ISAAC, "--json").exit_code == 2
    assert not edh.calls("POST", "job")


def test_unknown_environment_names_only_warn(edh):
    result = edh.run("submit", "--definition", ISAAC, "--env", "MAX_ITERTIONS=5", "--yes", "--json")
    assert result.exit_code == 0
    assert any("MAX_ITERTIONS is not a documented setting" in w for w in doc(result)["warnings"])


# --- submit: EDH answers ---------------------------------------------------------------------------------


def test_submit_refused_by_aws_batch_explains_the_operator_step(edh):
    edh.transport.routes[("POST", f"{API}/job")] = errors("submit_refused")
    result = edh.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert result.exit_code == 5
    error = doc(result)["error"]
    assert "OP-I2" in error["hint"] and error["edh_status"] == 500
    assert error["edh_request_id"] == "00000000-0000-4000-8000-0000000000a2"
    assert len(edh.calls("POST", "job")) == 1                    # a write is never retried


def test_expired_token_and_feature_denial_exit_3(edh):
    edh.transport.routes[("GET", f"{API}/job_definition")] = errors("token_expired")
    expired = edh.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert expired.exit_code == 3 and "pai edh login" in doc(expired)["error"]["hint"]
    edh.transport.routes[("GET", f"{API}/job_definition")] = errors("feature_denied")
    denied = edh.run("submit", "--definition", ISAAC, "--yes", "--json")
    assert denied.exit_code == 3 and "AllowedUsers" in doc(denied)["error"]["hint"]
    assert not edh.calls("POST", "job")
    assert TOKEN not in expired.output + denied.output


def test_not_logged_in_exits_3(monkeypatch):
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: None)
    settings = EdhSettings(cluster_id="edh-demo", endpoint="https://edh.example.com", user=USER)
    transport = FakeTransport(default_routes())
    client = EdhClient(settings, store=TokenStore(settings, layers=("env",), environ={}), transport=transport)
    result = CliRunner().invoke(cmd_batch.batch, ["queues", "--json"], obj={"settings": settings, "client": client})
    assert result.exit_code == 3 and "pai edh login" in doc(result)["error"]["hint"]
    assert not transport.calls


def test_submit_transport_failure_finds_the_job_instead_of_resubmitting(edh):
    edh.transport.routes[("POST", f"{API}/job")] = EdhTransportError(None, "connection reset")
    result = edh.run("submit", "--definition", ISAAC, "--name", "pai-dev-isaac-lab-smoke-jdoe-20260101120000",
                     "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert doc(result)["data"]["job_id"] == RUNNING
    assert len(edh.calls("POST", "job")) == 1
    lost = edh.run("submit", "--definition", ISAAC, "--name", "never-arrived", "--yes", "--json")
    assert lost.exit_code == 7 and "before submitting again" in doc(lost)["error"]["hint"]


def test_submit_reply_without_an_id_falls_back_to_the_name(edh):
    edh.transport.routes[("POST", f"{API}/job")] = {"status": 200, "body": {"message": "ok", "success": True}}
    result = edh.run("submit", "--definition", ISAAC, "--name", "pai-dev-isaac-lab-smoke-jdoe-20260101120000",
                     "--yes", "--json")
    assert result.exit_code == 0 and doc(result)["data"]["job_id"] == RUNNING
    unknown = edh.run("submit", "--definition", ISAAC, "--name", "nowhere", "--yes", "--json")
    assert unknown.exit_code == 5 and "no job id" in doc(unknown)["error"]["message"]


# --- list, show -------------------------------------------------------------------------------------------


def test_list_defaults_and_projection(edh):
    result = edh.run("list", "--json")
    assert result.exit_code == 0, result.output
    assert edh.calls("GET", "jobs")[0]["params"] == {"time_range": "48"}
    jobs = doc(result)["data"]["jobs"]
    assert [j["id"] for j in jobs] == [RUNNING, SUCCEEDED, RUNNABLE]
    running = jobs[0]
    assert (running["status"], running["queue"], running["definition"], running["owner"]) == (
        "RUNNING", "pai-dev-gpu", f"{ISAAC}:2", USER)
    assert running["created_at"] == "2026-01-01T12:00:00Z" and running["region"] == "us-east-1"
    assert running["log_group"] == "/aws/batch/pai-dev-front-door"
    assert running["env_keys"] == ["DATASET_S3_URI", "MAX_ITERATIONS", "TASK"]
    assert "s3://example-datasets/private" not in result.stdout     # environment values are never printed
    assert jobs[1]["attempts"] == [{"exit_code": 0, "reason": "Essential container in task exited"}]
    assert jobs[1]["duration_seconds"] == 900


def test_list_filters_and_alias(edh):
    edh.run("list", "--since", "7d", "--status", "running", "--queue", "pai-dev-gpu", "--json")
    assert edh.calls("GET", "jobs")[-1]["params"] == {"time_range": "168", "job_status": "RUNNING",
                                                      "job_queue": "pai-dev-gpu"}
    alias = edh.run("jobs", "--json")
    assert alias.exit_code == 0 and len(doc(alias)["data"]["jobs"]) == 3
    assert edh.run("list", "--since", "40d").exit_code == 2
    assert edh.run("list", "--since", "soon").exit_code == 2


def test_list_watch_is_json_lines_and_waits_at_least_a_minute(edh, monkeypatch):
    pauses = []

    def fake_sleep(seconds):
        pauses.append(seconds)
        if len(pauses) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cmd_batch.time, "sleep", fake_sleep)
    result = edh.run("list", "--watch", "--interval", "5", "--json")
    assert result.exit_code == 130, result.output                  # Ctrl-C: interrupted, nothing cancelled
    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(lines) == 3 and all(line["schema"] == "pai.edh/v1" for line in lines)
    assert all(line["ok"] for line in lines[:2])
    assert lines[-1]["ok"] is False and lines[-1]["error"]["code"] == "interrupted"
    assert pauses == [60, 60]
    assert not edh.calls("DELETE", "job")


def test_logs_follow_exits_10_when_the_job_failed(edh, monkeypatch):
    jobs = reply("front_door_jobs.json")
    failed = copy.deepcopy(jobs["body"]["message"][1])
    failed.update(status="FAILED", statusReason="Essential container in task exited")
    failed["attempts"][0]["container"]["exitCode"] = 1
    edh.transport.routes[("GET", f"{API}/jobs")] = listing([failed])
    logs = FakeLogs([{"events": [{"timestamp": 1767268900000, "message": "boom"}], "nextForwardToken": "f/1"}])
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: FakeSession(logs))
    monkeypatch.setattr(cmd_batch.time, "sleep", lambda seconds: None)
    result = edh.run("logs", SUCCEEDED, "--follow", "--json")
    assert result.exit_code == 10, result.output
    final = [json.loads(line) for line in result.stdout.splitlines()][-1]
    assert final["error"]["code"] == "run-failed" and final["error"]["kind"] == "exit-code"


def test_failure_kinds_from_aws_batch_reasons():
    def failed(exit_code=None, reason="", container_reason=None, attempt_reason=None):
        attempt = {"container": {"exitCode": exit_code, "reason": container_reason}, "statusReason": attempt_reason}
        return {"status": "FAILED", "statusReason": reason, "attempts": [attempt]}

    assert cmd_batch.failure_kind(failed(1)) == "exit-code"
    assert cmd_batch.failure_kind(failed(137)) == "oom"
    assert cmd_batch.failure_kind(failed(None, container_reason="OutOfMemoryError: Container killed")) == "oom"
    assert cmd_batch.failure_kind(failed(124)) == "timeout"
    assert cmd_batch.failure_kind(failed(None, "Job attempt duration exceeded timeout")) == "timeout"
    assert cmd_batch.failure_kind(failed(64)) == "run-id-conflict"
    assert cmd_batch.failure_kind(failed(None, attempt_reason="Host EC2 (instance i-example) terminated.")) \
        == "host-terminated"
    assert cmd_batch.failure_kind(failed(None, container_reason="CannotPullContainerError: denied")) == "image-pull"
    assert cmd_batch.failure_kind(failed(None, "Dependent Job failed")) == "dependency-failed"
    assert cmd_batch.failure_kind(failed(None, "MISCONFIGURATION:JOB_RESOURCE_REQUIREMENT")) == "unschedulable"
    assert cmd_batch.failure_kind(failed(143, "Cancelled with pai edh by jdoe")) == "cancelled"


def test_show_finds_own_job_and_refuses_others(edh):
    result = edh.run("show", SUCCEEDED, "--json")
    assert result.exit_code == 0, result.output
    assert doc(result)["data"]["status"] == "SUCCEEDED"
    assert edh.calls("GET", "jobs")[0]["params"] == {"time_range": "72"}
    missing = edh.run("show", SOMEONE_ELSES, "--json")
    assert missing.exit_code == 4 and "--since" in doc(missing)["error"]["hint"]
    assert edh.run("show", "not-a-job").exit_code == 2


def test_show_also_searches_the_configured_queue(monkeypatch):
    harness = Harness(batch={"default_queue": "pai-dev-gpu"})
    listings = iter([listing([]), listing(reply("front_door_jobs.json")["body"]["message"])])
    harness.transport.routes[("GET", f"{API}/jobs")] = lambda call: next(listings)
    result = harness.run("show", RUNNING, "--json")
    assert result.exit_code == 0, result.output
    assert [c["params"].get("job_queue") for c in harness.calls("GET", "jobs")] == [None, "pai-dev-gpu"]


# --- cancel -----------------------------------------------------------------------------------------------


def test_cancel_own_running_job(edh):
    result = edh.run("cancel", RUNNING, "--yes", "--json")
    assert result.exit_code == 0, result.output
    deletes = edh.calls("DELETE", "job")
    assert len(deletes) == 1
    assert deletes[0]["form"] == {"job_id": RUNNING, "reason": "Cancelled with pai edh by jdoe"}
    assert doc(result)["data"] == {"job_id": RUNNING, "name": "pai-dev-isaac-lab-smoke-jdoe-20260101120000",
                                   "previous_status": "RUNNING", "cancelled": True}


def test_cancel_refuses_jobs_that_are_not_the_callers(edh):
    result = edh.run("cancel", SOMEONE_ELSES, "--yes", "--json")
    assert result.exit_code == 4
    assert not edh.calls("DELETE", "job")                         # never sent for a job outside the own listing


def test_cancel_maps_edh_ownership_refusal_to_not_found(edh):
    edh.transport.routes[("DELETE", f"{API}/job")] = errors("cancel_not_owner")
    result = edh.run("cancel", RUNNING, "--yes", "--json")
    assert result.exit_code == 4 and "belong" in doc(result)["error"]["message"]


def test_cancel_finished_job_is_a_no_op_and_confirmation_is_required(edh):
    done = edh.run("cancel", SUCCEEDED, "--yes", "--json")
    assert done.exit_code == 0 and doc(done)["data"]["cancelled"] is False
    unconfirmed = edh.run("cancel", RUNNABLE)
    assert unconfirmed.exit_code == 2
    assert not edh.calls("DELETE", "job")
    custom = edh.run("cancel", RUNNABLE, "--reason", "wrong\nsettings", "--yes")
    assert custom.exit_code == 0
    assert edh.calls("DELETE", "job")[0]["form"]["reason"] == "wrong settings"


# --- logs -------------------------------------------------------------------------------------------------


def test_logs_without_aws_credentials_explains_where_to_look(edh):
    result = edh.run("logs", RUNNING)
    assert result.exit_code == 0, result.output
    out = result.stdout
    assert "https://edh.example.com/containers/batch/list" in out and "My Batch Jobs" in out
    assert "isaac-lab/default/0123456789abcdef0123456789abcdef" in out
    assert ("https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#logsV2:log-groups/log-group/"
            "$252Faws$252Fbatch$252Fpai-dev-front-door/log-events/isaac-lab$252Fdefault$252F") in out
    data = doc(edh.run("logs", RUNNING, "--json"))["data"]
    assert data["aws_credentials"] is False and len(data["how_to_view"]) == 3
    assert data["log_group"] == "/aws/batch/pai-dev-front-door"


def test_logs_job_without_stream_yet(edh):
    data = doc(edh.run("logs", RUNNABLE, "--json"))["data"]
    assert data["log_stream"] is None and data["console_url"].endswith("pai-dev-front-door")


def test_logs_never_guesses_a_region(edh, monkeypatch):
    jobs = reply("front_door_jobs.json")
    for job in jobs["body"]["message"]:
        job.pop("jobArn")
    edh.transport.routes[("GET", f"{API}/jobs")] = jobs
    edh.settings.region = None
    asked = []
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: asked.append(region))
    result = edh.run("logs", RUNNING, "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["console_url"] is None and not asked             # no Region, so no AWS call and no made-up link
    assert "CloudWatch console of the job's Region" in data["how_to_view"][1]


class FakeLogs:
    def __init__(self, pages=None, error=None):
        self.pages = list(pages or [])
        self.error = error
        self.calls = []

    def get_log_events(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        if self.pages:
            return self.pages.pop(0)
        return {"events": [], "nextForwardToken": kwargs.get("nextToken")}


class FakeSession:
    def __init__(self, logs):
        self.logs = logs

    def client(self, name, region_name=None):
        assert name == "logs" and region_name == "us-east-1"
        return self.logs


def test_logs_with_aws_credentials_reads_cloudwatch(edh, monkeypatch):
    logs = FakeLogs([{"events": [{"timestamp": 1767268900000, "message": "iteration 1\n"},
                                 {"timestamp": 1767268901000, "message": "iteration 2\n"}],
                      "nextForwardToken": "f/2"}])
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: FakeSession(logs))
    result = edh.run("logs", SUCCEEDED)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["iteration 1", "iteration 2"]
    assert logs.calls[0] == {"logGroupName": "/aws/batch/pai-dev-front-door",
                             "logStreamName": "gr00t/default/fedcba9876543210fedcba9876543210", "startFromHead": True}


def test_logs_follow_json_lines_until_the_job_ends(edh, monkeypatch):
    logs = FakeLogs([{"events": [{"timestamp": 1767268900000, "message": "done"}], "nextForwardToken": "f/1"}])
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: FakeSession(logs))
    monkeypatch.setattr(cmd_batch.time, "sleep", lambda seconds: None)
    result = edh.run("logs", SUCCEEDED, "--follow", "--json")
    assert result.exit_code == 0, result.output
    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert lines[0]["data"]["event"]["message"] == "done"
    assert lines[-1]["data"]["status"] == "SUCCEEDED" and len(lines) == 2


def test_logs_access_denied_exits_3_with_the_portal_way(edh, monkeypatch):
    from botocore.exceptions import ClientError

    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetLogEvents")
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: FakeSession(FakeLogs(error=denied)))
    result = edh.run("logs", SUCCEEDED, "--json")
    assert result.exit_code == 3
    hint = doc(result)["error"]["hint"]
    assert "logs:GetLogEvents" in hint and "https://edh.example.com/containers/batch/list" in hint


# --- helpers ----------------------------------------------------------------------------------------------


def test_price_list_parsing_and_absent_credentials(monkeypatch):
    product = {"terms": {"OnDemand": {"T": {"priceDimensions": {"D": {"pricePerUnit": {"USD": "3.0042400000"}}}}}}}

    class Pricing:
        def get_products(self, **kwargs):
            filters = {f["Field"]: f["Value"] for f in kwargs["Filters"]}
            assert filters["instanceType"] == "g6e.4xlarge" and filters["regionCode"] == "us-east-1"
            return {"PriceList": [json.dumps(product)]}

    class Session:
        def client(self, name, region_name=None):
            assert name == "pricing"
            return Pricing()

    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: Session())
    assert cmd_batch.hourly_price_usd("g6e.4xlarge", "us-east-1", None) == pytest.approx(3.00424)
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: None)
    assert cmd_batch.hourly_price_usd("g6e.4xlarge", "us-east-1", None) is None


def test_durations_and_short_images():
    assert cmd_batch._seconds("90", "s", "--timeout") == 90
    assert cmd_batch._seconds("2h", "s", "--timeout") == 7200
    assert cmd_batch._since("48") == 48 * 3600
    assert cmd_batch._hours(90) == 1
    assert cmd_batch._short_image("registry.example.com/physical-ai/isaac-lab@sha256:" + "ab" * 32) == (
        "physical-ai/isaac-lab@sha256:abababababab")
    assert cmd_batch._short_image("public.ecr.aws/amazonlinux/amazonlinux:2023") == "amazonlinux/amazonlinux:2023"


# --- registration -----------------------------------------------------------------------------------------


def test_register_adds_the_batch_group():
    import click

    group = click.Group("edh")
    cmd_batch.register(group)
    assert set(group.commands["batch"].commands) >= {"queues", "definitions", "submit", "list", "jobs", "show",
                                                     "cancel", "logs"}


def test_pai_edh_batch_through_the_edh_group(edh):
    try:
        from pai.commands import edh as edh_command
    except ImportError:
        pytest.skip("the pai edh group is not installed")
    import click

    cli = click.Group("pai")
    edh_command.register(cli)
    result = CliRunner().invoke(cli, ["edh", "--json", "batch", "queues"],
                                obj={"settings": edh.settings, "client": edh.client})
    assert result.exit_code == 0, result.output
    assert doc(result)["command"] == "batch.queues"


def test_importing_the_module_does_not_import_boto3():
    code = "import sys, pai.edh.cmd_batch; print('boto3' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=REPO, check=True)
    assert out.stdout.strip() == "False"


# --- Terraform: ownership boundary and policy scope (static) -------------------------------------------


def _tf(name: str) -> str:
    return (TF / name).read_text()


def _tf_code(name: str) -> str:
    """The file without comments (full-line and trailing `# ...`), so prose cannot satisfy or trip a check."""
    lines = []
    for line in _tf(name).splitlines():
        if line.lstrip().startswith("#"):
            continue
        lines.append(re.sub(r'\s+#\s.*$', "", line) if line.count('"') % 2 == 0 else line)
    return "\n".join(lines)


def test_terraform_front_door_writes_no_edh_object():
    text = _tf_code("batch_front_door.tf") + _tf_code("batch_front_door_variables.tf")
    for forbidden in ("aws_iam_role_policy_attachment", "aws_iam_policy_attachment", 'resource "aws_iam_role_policy"',
                      "aws_iam_role_policies_exclusive", "aws_iam_role_policy_attachments_exclusive",
                      'resource "aws_ssm_parameter"', "local-exec", "remote-exec", 'data "external"', "0.0.0.0/0",
                      "iam:PassRole", "RegisterJobDefinition"):
        assert forbidden not in text, forbidden
    assert not re.search(r"^\s*import\s*\{", text, re.M)
    # PAI never sets EDH's own tag keys (only the visibility tag); condition keys in the policy are fine.
    assert not re.search(r'^\s*"edh:(ClusterId|JobOwner|JobProject|NodeType)"\s*=', text, re.M)


def test_terraform_front_door_scopes_the_submit_policy():
    text = _tf_code("batch_front_door.tf")
    short = text.replace("arn:${local.bfd_partition}:batch:${local.bfd_region}:${local.bfd_account}:", '"')
    # The stable submit policy: PAI's queues and job-definition revisions by the name prefix (never all queues),
    # gated by the cluster's visibility tag and pai:protected, so it is attached once in the one-time setup.
    assert '"job-definition/${local.bfd_prefix}*:*"' in short
    assert '"job-queue/${local.bfd_prefix}*"' in short
    assert not re.search(r'job-queue/\*"', text) and not re.search(r'job-definition/\*"', text)
    assert '"aws:ResourceTag/${local.bfd_visibility_tag_key}" = "true"' in text
    assert re.search(r'"aws:ResourceTag/pai:protected"\s+= "true"', text)
    assert "create_before_destroy = true" in text
    variables = _tf_code("batch_front_door_variables.tf")
    assert 'regex("^pai-([a-z0-9]+-)*$"' in variables
    assert "@sha256:[0-9a-f]{64}$" in variables
    assert ':compute-environment/edh-' in variables                # EDH-owned compute environments refused
