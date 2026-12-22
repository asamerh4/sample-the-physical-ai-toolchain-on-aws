"""Tests for `pai edh runs` (pai/edh/cmd_runs.py): RUN references, list, show, watch, logs, artifacts, cancel,
rerun and keep.

Offline, with the harness of ``test_run.py``: a fake EDH transport (the caller's own Batch listing), this computer's
run records in a temporary state directory, and a fake AWS session for the run records, CloudWatch Logs and S3
outputs. Both directions are covered: the caller's own runs are found, read, cancelled and rerun exactly; jobs outside
the caller's listing, records without read access, path escapes and stale revisions are refused, and nothing is sent.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from pai.edh import cmd_batch, cmd_run, cmd_runs


def _harness():
    """The shared harness of test_run.py, loaded by path (works in every pytest import mode)."""
    if "test_run" not in sys.modules:
        spec = importlib.util.spec_from_file_location("test_run", Path(__file__).with_name("test_run.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules["test_run"] = module
        spec.loader.exec_module(module)
    return sys.modules["test_run"]


h = _harness()

NOW = h.NOW
USER = h.USER
OUTPUTS, RECORDS, MODELS = h.OUTPUTS, h.RECORDS, h.MODELS
RUN_A = "isaac-lab-ppo-261218-080000-aaaa"
RUN_B = "isaac-lab-ppo-261217-080000-bbbb"
JOB_A = "6f1c2a3b-0000-4000-8000-0000000000d1"
JOB_B = "6f1c2a3b-0000-4000-8000-0000000000d2"
PORTAL_JOB = "9a8b7c6d-0000-4000-8000-0000000000e1"
PORTAL_RUN = "isaac-lab-ppo-j9a8b7c6d0000"


@pytest.fixture
def edh(monkeypatch):
    monkeypatch.setattr(cmd_run, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(cmd_run, "_now", lambda: NOW)
    hexes = iter(f"{n:04x}" for n in range(0x100, 0x400))
    monkeypatch.setattr(cmd_run, "_random_hex", lambda: next(hexes))
    monkeypatch.setattr(cmd_run, "checkout_state", lambda: ("0123456789ab", False))
    monkeypatch.setattr(cmd_run, "price_quote", lambda instance_type, region, settings, client, reasons=None:
                        cmd_run.pricing.PriceQuote(3.00424, "aws-price-list", instance_type, region))
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: None)
    monkeypatch.setattr(cmd_run, "local_module", lambda: None)
    return h.Harness()


def aws(monkeypatch, session):
    monkeypatch.setattr(cmd_run, "aws_session", lambda settings, region: session)


def submit(edh, *args) -> str:
    """A real `pai edh run` submit: it writes this computer's record and returns the run id."""
    result = edh.run(*args, "--yes", "--json")
    assert result.exit_code == 0, result.output
    return h.doc(result)["data"]["run_id"]


def record(run_id: str, *, job_id: str | None, state: str = "submitted", created: datetime = NOW,
           entry: str = "isaac-lab-ppo", backend: str = "batch", **extra) -> dict:
    data = {"schema": "pai.edh.run/v1", "run_id": run_id, "entry": {"id": entry, "version": 1, "digest": "0" * 12},
            "preset": "smoke", "settings": {"task": "Isaac-Velocity-Flat-G1-v0", "num_envs": "256",
                                            "max_iterations": "10", "framework": "rsl_rl"},
            "inputs": {}, "parents": [], "backend": {"kind": backend}, "edh": {"job_id": job_id},
            "source": {"tool": "cli"}, "owner": {"user": USER}, "created_at": cmd_run.iso(created), "state": state,
            "outputs": {"uri": f"s3://{OUTPUTS}/edh-runs/{entry}/{run_id}/", "records_uri": f"s3://{RECORDS}/v1"},
            "image": {"uri": h.IMAGE, "contract": "v1"}, "price": {"hourly": 3.00424}}
    data.update(extra)
    cmd_run.write_record(data)
    return data


# =============================================================================================================
# RUN references
# =============================================================================================================

def test_last_and_last_entry_resolve_to_the_newest_and_the_newest_succeeded(edh):
    record(RUN_A, job_id=JOB_A)
    record(RUN_B, job_id=JOB_B, created=NOW - timedelta(days=1))
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "RUNNING"),
                          h.job(JOB_B, RUN_B, "isaac-lab-ppo", "SUCCEEDED", created=NOW - timedelta(days=1))]
    last = h.doc(edh.runs("show", "@last", "--json"))["data"]
    assert last["run_id"] == RUN_A and last["state"] == "running"
    succeeded = h.doc(edh.runs("show", "@last:isaac-lab-ppo", "--json"))["data"]
    assert succeeded["run_id"] == RUN_B and succeeded["state"] == "succeeded"
    missing = edh.runs("show", "@last:gpu-check", "--json")
    assert missing.exit_code == 4 and "no succeeded run of gpu-check" in h.doc(missing)["error"]["message"]
    unknown = edh.runs("show", "@last:nope", "--json")
    assert unknown.exit_code == 2


def test_prefixes_job_ids_and_portal_runs_resolve(edh):
    record(RUN_A, job_id=JOB_A)
    record(RUN_B, job_id=JOB_B)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "RUNNING"),
                          h.job(PORTAL_JOB, None, "isaac-lab-ppo", "SUCCEEDED")]
    by_prefix = h.doc(edh.runs("show", "isaac-lab-ppo-261218", "--json"))["data"]
    assert by_prefix["run_id"] == RUN_A
    ambiguous = edh.runs("show", "isaac-lab-ppo-2612", "--json")
    assert ambiguous.exit_code == 2 and "matches several runs" in h.doc(ambiguous)["error"]["message"]
    by_job = h.doc(edh.runs("show", JOB_A, "--json"))["data"]
    assert by_job["run_id"] == RUN_A and by_job["job_id"] == JOB_A
    portal = h.doc(edh.runs("show", PORTAL_JOB, "--json"))["data"]
    assert portal["run_id"] == PORTAL_RUN and portal["source"] == "portal"
    assert h.doc(edh.runs("show", PORTAL_RUN, "--json"))["data"]["job_id"] == PORTAL_JOB
    nowhere = edh.runs("show", "isaac-lab-ppo-261201-000000-ffff", "--json")
    assert nowhere.exit_code == 4
    bad = edh.runs("show", "Not A Run", "--json")
    assert bad.exit_code == 2


def test_another_users_job_is_never_found(edh):
    edh.transport.jobs = []  # EDH lists only the caller's own jobs; another user's job id is simply absent
    result = edh.runs("show", h.OTHER_JOB, "--json")
    assert result.exit_code == 4 and "EDH lists only your own jobs" in h.doc(result)["error"]["hint"]


# =============================================================================================================
# list
# =============================================================================================================

def test_list_merges_local_records_the_edh_listing_and_the_index(edh, monkeypatch):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "SUCCEEDED", started=NOW, stopped=NOW + timedelta(minutes=2)),
                          h.job(PORTAL_JOB, None, "isaac-lab-ppo", "RUNNING")]
    edh.settings.runs = {"records_bucket": RECORDS}
    old = {"run_id": "gr00t-n17-finetune-261120-100000-cccc", "entry": "gr00t-n17-finetune",
           "owner": {"user": USER, "verified": True}, "source": "cli", "state": "succeeded",
           "created_at": "2026-12-12T10:00:00Z", "runtime_s": 3600, "result": "embodiment g1_dex3, 15 steps"}
    teammate = dict(old, run_id="gr00t-n17-finetune-261120-110000-dddd", owner={"user": "alice", "verified": True})
    s3 = h.FakeS3({(RECORDS, f"v1/index/2026-12/gr00t-n17-finetune/{old['run_id']}.json"): json.dumps(old).encode(),
                   (RECORDS, f"v1/index/2026-12/gr00t-n17-finetune/{teammate['run_id']}.json"):
                       json.dumps(teammate).encode()})
    aws(monkeypatch, h.FakeSession(s3))
    result = edh.runs("list", "--since", "14d", "--json")
    assert result.exit_code == 0, result.output
    rows = {r["run_id"]: r for r in h.doc(result)["data"]["runs"]}
    assert rows[RUN_A]["state"] == "succeeded" and rows[RUN_A]["runtime_s"] == 120
    assert rows[PORTAL_RUN]["source"] == "portal" and rows[PORTAL_RUN]["state"] == "running"
    assert rows[old["run_id"]]["result"] == "embodiment g1_dex3, 15 steps"
    assert teammate["run_id"] not in rows, "without --team only your own runs"
    assert edh.calls("GET", "jobs")[0]["params"]["time_range"] == "336"
    team = {r["run_id"] for r in h.doc(edh.runs("list", "--since", "14d", "--team", "--json"))["data"]["runs"]}
    assert teammate["run_id"] in team
    only = h.doc(edh.runs("list", "--since", "14d", "--source", "portal", "--json"))["data"]["runs"]
    assert [r["run_id"] for r in only] == [PORTAL_RUN]
    gr00t = h.doc(edh.runs("list", "--since", "14d", "--entry", "gr00t-n17-finetune", "--json"))["data"]["runs"]
    assert [r["run_id"] for r in gr00t] == [old["run_id"]]


def test_list_without_aws_credentials_names_what_is_missing(edh):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "RUNNING")]
    result = edh.runs("list", "--json")
    assert result.exit_code == 0, result.output
    data = h.doc(result)["data"]
    assert [r["run_id"] for r in data["runs"]] == [RUN_A]
    assert "result" in data["missing"]
    assert any("desktop read grant (one-time setup step OP-I3)" in w for w in h.doc(result)["warnings"])
    assert edh.runs("list", "--since", "soon").exit_code == 2


# =============================================================================================================
# show, artifacts
# =============================================================================================================

def _outputs(run_id: str) -> dict:
    prefix = f"edh-runs/isaac-lab-ppo/{run_id}/"
    return {(OUTPUTS, prefix + "rsl_rl/g1/run1/model_9.pt"): b"weights",
            (OUTPUTS, prefix + "rsl_rl/g1/run1/params/agent.yaml"): b"agent: {}",
            (OUTPUTS, prefix + "events.out.tfevents.1"): b"tb",
            (RECORDS, f"v1/runs/isaac-lab-ppo/{run_id}/status.json"): json.dumps(
                {"state": "succeeded", "exit_code": 0, "result": "iteration 10/10, mean reward 0.42"}).encode()}


def test_show_combines_the_record_edh_and_the_run_records(edh, monkeypatch):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "SUCCEEDED", started=NOW, stopped=NOW + timedelta(minutes=4),
                                exit_code=0)]
    aws(monkeypatch, h.FakeSession(h.FakeS3(_outputs(RUN_A))))
    result = edh.runs("show", RUN_A, "--json")
    assert result.exit_code == 0, result.output
    view = h.doc(result)["data"]
    assert view["state"] == "succeeded" and view["result"] == "iteration 10/10, mean reward 0.42"
    assert view["outputs"]["uri"] == f"s3://{OUTPUTS}/edh-runs/isaac-lab-ppo/{RUN_A}/"
    assert view["outputs"]["expires_on"] == "2027-01-01"
    assert {a["key"] for a in view["artifacts"]} == {"rsl_rl/g1/run1/model_9.pt", "rsl_rl/g1/run1/params/agent.yaml"}
    assert view["artifacts"][0]["artifacts"][0]["kind"] in ("rl-checkpoint", None)
    assert view["job"]["duration_seconds"] == 240 and view["cost_estimate"] == round((240 + 900) / 3600 * 3.00424, 2)
    assert view["next"] == [f"pai edh run arena-g1-velocity-eval --checkpoint {RUN_A} --watch"]
    human = edh.runs("show", RUN_A)
    assert "result        iteration 10/10" in human.stdout and "expires 2027-01-01" in human.stdout


def test_show_of_a_failed_run_names_the_kind_and_shows_a_local_record_without_edh(edh):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "FAILED", exit_code=137)]
    view = h.doc(edh.runs("show", RUN_A, "--json"))["data"]
    assert view["state"] == "failed" and view["kind"] == "oom" and view["next"] == []
    edh.transport.routes[("GET", f"{h.API}/jobs")] = h.EdhTransportError(None, "connection refused")
    offline = edh.runs("show", RUN_A, "--json")
    assert offline.exit_code == 0, offline.output
    assert any("EDH's current state is unknown" in w for w in h.doc(offline)["warnings"])


def test_artifacts_lists_downloads_and_never_writes_outside_the_folder(edh, monkeypatch, tmp_path):
    record(RUN_A, job_id=JOB_A)
    objects = _outputs(RUN_A)
    objects[(OUTPUTS, f"edh-runs/isaac-lab-ppo/{RUN_A}/../escape.txt")] = b"no"
    s3 = h.FakeS3(objects)
    aws(monkeypatch, h.FakeSession(s3))
    listed = h.doc(edh.runs("artifacts", RUN_A, "--json"))["data"]
    keys = {o["key"] for o in listed["objects"]}
    assert "rsl_rl/g1/run1/model_9.pt" in keys and listed["expires_on"] == "2027-01-01"
    target = tmp_path / "out"
    result = edh.runs("artifacts", RUN_A, "--download", str(target), "--include", "rsl_rl/**", "--json")
    assert result.exit_code == 0, result.output
    assert (target / "rsl_rl/g1/run1/model_9.pt").read_bytes() == b"weights"
    assert not (target / "events.out.tfevents.1").exists(), "--include limits the download"
    every = edh.runs("artifacts", RUN_A, "--download", str(target), "--json")
    assert any("would be written outside" in w for w in h.doc(every)["warnings"])
    assert not (tmp_path / "escape.txt").exists()


def test_artifacts_uri_needs_no_credentials_and_a_denied_read_exits_3(edh, monkeypatch):
    record(RUN_A, job_id=JOB_A)
    uri = edh.runs("artifacts", RUN_A, "--uri")
    assert uri.exit_code == 0 and uri.stdout.strip() == f"s3://{OUTPUTS}/edh-runs/isaac-lab-ppo/{RUN_A}/"
    denied = edh.runs("artifacts", RUN_A, "--json")
    assert denied.exit_code == 3 and "OP-I3" in h.doc(denied)["error"]["message"]
    aws(monkeypatch, h.FakeSession(h.FakeS3({}, denied={OUTPUTS})))
    assert edh.runs("artifacts", RUN_A, "--json").exit_code == 3


# =============================================================================================================
# logs
# =============================================================================================================

def test_logs_from_cloudwatch_with_tail(edh, monkeypatch):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "SUCCEEDED")]
    logs = h.FakeLogs(["line 1", "line 2", "token=abcdef123456 secret", "line 4"])
    aws(monkeypatch, h.FakeSession(logs=logs))
    result = edh.runs("logs", RUN_A, "--tail", "2")
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["token=[REDACTED] secret", "line 4"]
    assert logs.calls[0]["startFromHead"] is False and logs.calls[0]["limit"] == 2
    assert logs.calls[0]["logGroupName"] == "/aws/batch/pai-dev-front-door"


def test_logs_of_a_run_whose_container_has_not_started_yet(edh, monkeypatch):
    # Batch names the log stream before the container starts; CloudWatch creates it with the first line. Seen on a
    # live cluster: the read must report "no lines yet", not a traceback.
    from botocore.exceptions import ClientError

    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "STARTING")]

    class StreamNotCreatedYet(h.FakeLogs):
        def get_log_events(self, **kwargs):
            self.calls.append(kwargs)
            raise ClientError({"Error": {"Code": "ResourceNotFoundException",
                                         "Message": "The specified log stream does not exist."}}, "GetLogEvents")

    logs = StreamNotCreatedYet()
    aws(monkeypatch, h.FakeSession(logs=logs))
    result = edh.runs("logs", RUN_A, "--tail", "5")
    assert result.exit_code == 0, result.output
    assert "No log lines yet" in result.output and f"pai edh runs logs {RUN_A} --follow" in result.output
    assert "Traceback" not in result.output and logs.calls


def test_logs_from_the_run_records_when_cloudwatch_is_not_readable(edh, monkeypatch):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "SUCCEEDED")]
    base = f"v1/logs/isaac-lab-ppo/{RUN_A}/"
    s3 = h.FakeS3({(RECORDS, base + "part-1-00001.log"): b"start\nstep 1\n",
                   (RECORDS, base + "part-1-00002.log"): b"step 2\ndone\n"})
    aws(monkeypatch, h.FakeSession(s3))
    result = edh.runs("logs", RUN_A, "--source", "records", "--json")
    assert result.exit_code == 0, result.output
    assert h.doc(result)["data"]["lines"] == ["start", "step 1", "step 2", "done"]
    assert h.doc(result)["data"]["source"] == "records"


def test_logs_without_credentials_print_where_to_read_them(edh):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "RUNNING")]
    result = edh.runs("logs", RUN_A)
    assert result.exit_code == 0, result.output
    assert "My Batch Jobs" in result.stdout and "https://edh.example.com/containers/batch/list" in result.stdout
    link = h.doc(edh.runs("logs", RUN_A, "--print-link", "--json"))["data"]
    assert link["console_url"].startswith(f"https://{h.REGION}.console.aws.amazon.com/cloudwatch/home")
    forced = edh.runs("logs", RUN_A, "--source", "cloudwatch", "--json")
    assert forced.exit_code == 3


def test_logs_follow_exits_10_when_the_run_failed_and_130_on_ctrl_c(edh, monkeypatch):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "FAILED", exit_code=1)]
    aws(monkeypatch, h.FakeSession(logs=h.FakeLogs(["oops"])))
    monkeypatch.setattr(cmd_run, "_sleep", lambda seconds: None)
    failed = edh.runs("logs", RUN_A, "--follow")
    assert failed.exit_code == 10 and "oops" in failed.stdout
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "RUNNING")]

    def interrupt(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(cmd_run, "_sleep", interrupt)
    stopped = edh.runs("logs", RUN_A, "--follow")
    assert stopped.exit_code == 130 and not edh.calls("DELETE", "job")


# =============================================================================================================
# watch
# =============================================================================================================

def test_watch_several_runs_shares_one_listing(edh, monkeypatch):
    clock = h.Clock()
    monkeypatch.setattr(cmd_run, "_monotonic", clock.monotonic)
    monkeypatch.setattr(cmd_run, "_sleep", clock.sleep)
    monkeypatch.setattr(cmd_run, "_now", clock.now)
    record(RUN_A, job_id=JOB_A)
    record(RUN_B, job_id=JOB_B)
    edh.transport.jobs_script = [
        lambda: [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "RUNNING"), h.job(JOB_B, RUN_B, "isaac-lab-ppo", "RUNNABLE")],
        lambda: [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "SUCCEEDED", exit_code=0),
                 h.job(JOB_B, RUN_B, "isaac-lab-ppo", "SUCCEEDED", exit_code=0)]]
    result = edh.runs("watch", RUN_A, RUN_B, "--json")
    assert result.exit_code == 0, result.output
    final = h.lines(result)[-1]["data"]
    assert {r["run_id"]: r["state"] for r in final["runs"]} == {RUN_A: "succeeded", RUN_B: "succeeded"}
    # one listing resolves both runs, and each watch listing (at most once a minute) serves both runs together
    assert len(edh.calls("GET", "jobs")) == 2


def test_watch_of_a_run_that_already_ended(edh):
    record(RUN_B, job_id=JOB_B, state="failed", created=NOW - timedelta(days=20))
    edh.transport.jobs = []
    result = edh.runs("watch", RUN_B, "--json")
    assert result.exit_code == 10
    assert h.doc(result)["error"]["kind"] == "failed"


# =============================================================================================================
# cancel
# =============================================================================================================

def test_cancel_only_a_job_of_the_callers_own_listing(edh):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "RUNNING")]
    unconfirmed = edh.runs("cancel", RUN_A)
    assert unconfirmed.exit_code == 2 and not edh.calls("DELETE", "job")
    result = edh.runs("cancel", RUN_A, "--yes", "--json")
    assert result.exit_code == 0, result.output
    [delete] = edh.calls("DELETE", "job")
    assert delete["form"] == {"job_id": JOB_A, "reason": f"Cancelled with pai edh by {USER}"}
    assert cmd_run.read_record(RUN_A)["state"] == "cancelled"
    edh.transport.jobs = []
    gone = edh.runs("cancel", RUN_B, "--yes", "--json")
    assert gone.exit_code == 4 and len(edh.calls("DELETE", "job")) == 1


def test_cancel_with_an_expired_token_exits_3_and_sends_nothing(edh):
    record(RUN_A, job_id=JOB_A)
    edh.transport.routes[("GET", f"{h.API}/jobs")] = {"status": 401, "body": {"success": False,
                                                                              "message": "Not authorized"}}
    result = edh.runs("cancel", JOB_A, "--yes", "--json")
    assert result.exit_code == 3 and not edh.calls("DELETE", "job")


def test_cancel_by_run_id_with_an_expired_token_exits_3(edh):
    record(RUN_A, job_id=JOB_A)
    edh.transport.routes[("GET", f"{h.API}/jobs")] = {"status": 401, "body": {"success": False,
                                                                              "message": "Not authorized"}}
    result = edh.runs("cancel", RUN_A, "--yes", "--json")
    assert result.exit_code == 3, result.output
    assert not edh.calls("DELETE", "job")
    shown = edh.runs("show", RUN_A, "--json")
    assert shown.exit_code == 0, "a read-only command still shows this computer's record"


def test_an_old_record_takes_its_final_state_from_the_run_records_index(edh, monkeypatch):
    old = "isaac-lab-ppo-261201-080000-0aaa"
    record(old, job_id=JOB_B, created=NOW - timedelta(days=17))
    edh.transport.jobs = []  # gone from AWS Batch after about a week
    index = {"run_id": old, "entry": "isaac-lab-ppo", "owner": {"user": USER}, "state": "succeeded",
             "created_at": "2026-12-01T08:00:00Z", "result": "iteration 10/10"}
    s3 = h.FakeS3({(RECORDS, f"v1/index/2026-12/isaac-lab-ppo/{old}.json"): json.dumps(index).encode()})
    aws(monkeypatch, h.FakeSession(s3))
    view = h.doc(edh.runs("show", old, "--json"))["data"]
    assert view["state"] == "succeeded"


def test_cancel_of_a_finished_run_is_a_no_op(edh):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "SUCCEEDED")]
    result = edh.runs("cancel", RUN_A, "--yes", "--json")
    assert result.exit_code == 0 and h.doc(result)["data"]["cancelled"] is False
    assert not edh.calls("DELETE", "job")


# =============================================================================================================
# rerun
# =============================================================================================================

def test_rerun_posts_the_recorded_form_with_only_the_run_id_changed(edh):
    first = submit(edh, "isaac-lab-ppo", "--max-iterations", "20")
    edh.transport.jobs = [h.job(h.JOB_ID, first, "isaac-lab-ppo", "SUCCEEDED")]
    result = edh.runs("rerun", first, "--yes", "--json")
    assert result.exit_code == 0, result.output
    original, again = edh.posts()[0]["form"], edh.posts()[1]["form"]
    assert again["job_name"] != original["job_name"]
    assert {k: v for k, v in again.items() if k not in ("job_name", "envVars")} == {
        k: v for k, v in original.items() if k not in ("job_name", "envVars")}
    same = lambda form: {k: v for k, v in h.env_map(form).items() if k not in ("PAI_RUN_ID", "PAI_RUN_META")}  # noqa
    assert same(again) == same(original) and h.env_names(again) == h.env_names(original)
    assert h.env_map(again)["PAI_RUN_ID"] == again["job_name"]
    rerun = cmd_run.read_record(again["job_name"])
    assert rerun["rerun_of"] == first and rerun["outputs"]["uri"].endswith(f"/{again['job_name']}/")


def test_rerun_with_set_rerenders_only_that_setting(edh):
    first = submit(edh, "isaac-lab-ppo")
    edh.transport.jobs = [h.job(h.JOB_ID, first, "isaac-lab-ppo", "SUCCEEDED")]
    result = edh.runs("rerun", first, "--set", "max_iterations=200", "--yes", "--json")
    assert result.exit_code == 0, result.output
    values = h.env_map(edh.posts()[1]["form"])
    assert values["MAX_ITERATIONS"] == "200" and values["NUM_ENVS"] == "256"
    bad = edh.runs("rerun", first, "--set", "max_iterations=0", "--yes", "--json")
    assert bad.exit_code == 2 and len(edh.posts()) == 2


def test_rerun_of_an_inactive_revision_needs_latest(edh):
    first = submit(edh, "isaac-lab-ppo")
    edh.transport.definitions[1] = h.definition("isaac-lab-ppo", revision=5)
    edh.transport.jobs = [h.job(h.JOB_ID, first, "isaac-lab-ppo", "SUCCEEDED")]
    stale = edh.runs("rerun", first, "--yes", "--json")
    assert stale.exit_code == 8 and "--latest" in h.doc(stale)["error"]["message"]
    assert len(edh.posts()) == 1
    latest = edh.runs("rerun", first, "--latest", "--yes", "--json")
    assert latest.exit_code == 0, latest.output
    form = edh.posts()[1]["form"]
    assert form["job_definition"].endswith("pai-dev-isaac-lab-ppo:5")
    assert h.env_map(form)["NUM_ENVS"] == "256", "--latest keeps the recorded settings"
    assert cmd_run.read_record(form["job_name"])["rerun_of"] == first


def test_rerun_of_a_portal_run_rebuilds_the_request_from_its_job(edh):
    edh.transport.jobs = [h.job(PORTAL_JOB, None, "isaac-lab-ppo", "SUCCEEDED",
                                env={"NUM_ENVS": "1024", "MAX_ITERATIONS": "30", "TASK": "Isaac-Velocity-Flat-G1-v0",
                                     "FRAMEWORK": "rsl_rl"})]
    result = edh.runs("rerun", PORTAL_RUN, "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    plan = h.doc(result)["data"]
    values = h.env_map(plan["request"])
    assert values["NUM_ENVS"] == "1024" and values["MAX_ITERATIONS"] == "30"
    assert plan["record"]["rerun_of"] == PORTAL_RUN
    assert not edh.posts()


# =============================================================================================================
# keep
# =============================================================================================================

def test_keep_copies_the_kind_artifacts_and_is_idempotent(edh, monkeypatch):
    record(RUN_A, job_id=JOB_A, entry="isaac-lab-ppo")
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "SUCCEEDED")]
    s3 = h.FakeS3(_outputs(RUN_A))
    aws(monkeypatch, h.FakeSession(s3))
    result = edh.runs("keep", RUN_A, "--json")
    assert result.exit_code == 0, result.output
    data = h.doc(result)["data"]
    assert data["kept_uri"] == f"s3://{MODELS}/edh-runs/isaac-lab-ppo/{RUN_A}/" and data["objects"] == 1
    assert [c[1].rsplit("/", 1)[-1] for c in s3.copies] == ["model_9.pt"], "only artifacts that carry a kind"
    kept = json.loads(s3.objects[(MODELS, f"edh-runs/isaac-lab-ppo/{RUN_A}/kept.json")])
    assert kept["run_id"] == RUN_A and kept["by"] == USER
    assert cmd_run.read_record(RUN_A)["kept"]["uri"] == data["kept_uri"]
    second = edh.runs("keep", RUN_A, "--json")
    assert second.exit_code == 0 and h.doc(second)["data"]["already_kept"] is True
    assert len(s3.copies) == 1
    s3.objects.pop((MODELS, f"edh-runs/isaac-lab-ppo/{RUN_A}/kept.json"))
    everything = edh.runs("keep", RUN_A, "--all", "--json")
    assert everything.exit_code == 0 and h.doc(everything)["data"]["objects"] == 3


def test_keep_needs_credentials_and_the_models_bucket(edh, monkeypatch):
    record(RUN_A, job_id=JOB_A)
    edh.transport.jobs = [h.job(JOB_A, RUN_A, "isaac-lab-ppo", "SUCCEEDED")]
    assert edh.runs("keep", RUN_A, "--json").exit_code == 3
    edh.settings.runs = {}
    aws(monkeypatch, h.FakeSession(h.FakeS3(_outputs(RUN_A))))
    unknown = edh.runs("keep", RUN_A, "--json")
    assert unknown.exit_code == 4 and "edh.runs.modelsBucket" in h.doc(unknown)["error"]["hint"]


# =============================================================================================================
# EKS runs (through pai.edh.eks_backend)
# =============================================================================================================

def test_eks_runs_are_listed_shown_cancelled_and_their_logs_explained(edh, monkeypatch):
    run_id = "cosmos3-nano-generate-261218-090000-0eee"
    fake = h.FakeEks()
    fake.list_jobs = lambda client, settings, namespace=None: [
        {"name": run_id, "uid": "uid-7", "cluster": "pai-cosmos", "namespace": "edh-jobs", "state": "Running",
         "created_at": "2026-12-18T09:00:00Z", "owner": USER}]
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: fake)
    edh.settings.eks = {"clusters": {"pai-cosmos": {"namespace": "edh-jobs"}}}
    rows = h.doc(edh.runs("list", "--json"))["data"]["runs"]
    assert [(r["run_id"], r["backend"], r["state"]) for r in rows] == [(run_id, "eks", "running")]
    shown = h.doc(edh.runs("show", run_id, "--json"))["data"]
    assert shown["eks"]["cluster"] == "pai-cosmos" and shown["k8s_job"] == run_id
    logs = edh.runs("logs", run_id)
    assert logs.exit_code == 0 and f"pai edh eks logs {run_id}" in logs.stdout
    cancel = edh.runs("cancel", run_id, "--yes", "--json")
    assert cancel.exit_code == 0, cancel.output
    assert ("cancel_job", run_id) in fake.calls and not edh.calls("DELETE", "job")


# =============================================================================================================
# Local runs (records written by the local-run module)
# =============================================================================================================

def test_local_run_records_are_shown_read_and_never_cancelled_or_kept(edh, tmp_path):
    folder = tmp_path / "pai-runs" / "gpu-check-261218-070000-abcd"
    (folder / "logs").mkdir(parents=True)
    (folder / "outputs" / "0" / "rsl_rl").mkdir(parents=True)
    (folder / "logs" / "container.log").write_text("PAI_GPU_CHECK ok NVIDIA L40S\npassword=hunter22\n")
    (folder / "status.json").write_text(json.dumps({"state": "succeeded", "exit_code": 0}))
    (folder / "outputs" / "0" / "rsl_rl" / "model_1.pt").write_bytes(b"w")
    record("gpu-check-261218-070000-abcd", job_id=None, state="planned", entry="gpu-check", backend="local",
           outputs={"local_dir": str(folder)})
    shown = h.doc(edh.runs("show", "gpu-check-261218-070000-abcd", "--json"))["data"]
    assert shown["state"] == "succeeded" and shown["backend"] == "local"
    assert shown["outputs"]["uri"] == f"file://{folder}/outputs/" and shown["outputs"]["expires_on"] is None
    logs = edh.runs("logs", "gpu-check-261218-070000-abcd")
    assert logs.stdout.splitlines() == ["PAI_GPU_CHECK ok NVIDIA L40S", "password=[REDACTED]"]
    files = h.doc(edh.runs("artifacts", "gpu-check-261218-070000-abcd", "--json"))["data"]["objects"]
    assert [f["key"] for f in files] == ["rsl_rl/model_1.pt"]
    record("gpu-check-261218-070500-abce", job_id=None, state="planned", entry="gpu-check", backend="local",
           outputs={"local_dir": str(tmp_path / "pai-runs" / "running")})
    cancel = edh.runs("cancel", "gpu-check-261218-070500-abce", "--yes", "--json")
    assert cancel.exit_code == 2 and "Ctrl-C" in h.doc(cancel)["error"]["message"]
    keep = edh.runs("keep", "gpu-check-261218-070000-abcd", "--json")
    assert keep.exit_code == 2
    assert not edh.calls("DELETE", "job")


# =============================================================================================================
# Hygiene of records and output
# =============================================================================================================

def test_no_record_holds_a_token_or_a_credential(edh, monkeypatch):
    submit(edh, "isaac-lab-ppo", "--label", "baseline")
    submit(edh, "gpu-check")
    for item in cmd_run.local_records():
        text = json.dumps(item)
        assert h.TOKEN not in text and "X-Edh-Token" not in text
        assert not cmd_run.batch._SECRET_VALUE.search(text)
    folder = cmd_run.runs_dir()
    if os.name != "nt":
        assert oct(folder.stat().st_mode & 0o777) == "0o700"
        assert all(oct(p.stat().st_mode & 0o777) == "0o600" for p in folder.glob("*.json"))


def test_a_foreign_writable_runs_folder_is_ignored(edh):
    submit(edh, "gpu-check")
    folder = cmd_run.runs_dir()
    if os.name == "nt":
        pytest.skip("POSIX permissions")
    os.chmod(folder, 0o777)
    try:
        assert cmd_run.local_records() == [], "records in a folder others can write are never trusted"
    finally:
        os.chmod(folder, 0o700)


def test_registration_adds_the_runs_group():
    import click

    group = click.Group("edh")
    cmd_runs.register(group)
    assert set(group.commands["runs"].commands) == {"list", "show", "watch", "logs", "artifacts", "cancel", "rerun",
                                                   "keep"}


def test_help_pages_render():
    import click

    group = click.Group("edh")
    cmd_runs.register(group)
    for name in group.commands["runs"].commands:
        result = CliRunner().invoke(group, ["runs", name, "--help"])
        assert result.exit_code == 0, (name, result.output)
