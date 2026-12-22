"""Tests for the run contract: ``edh-on-aws/catalog/job-layer/pai_run.py`` and its POSIX ``sh`` shim.

The wrapper runs as a real subprocess, the way an image runs it, against a fake S3 and a fake AWS Batch: a fake
``aws`` command on PATH that keeps objects in a temporary folder, honours ``--if-none-match``, can deny calls and
answer HTTP 409, and records every call. Local runs use ``file://`` records. The wrapper is started with ``-I -S``,
so boto3 is not importable and the AWS CLI path is the one under test; the boto3 path, the deadline and budget rules,
the reaper and the redaction are tested in process. Nothing here calls AWS.

Covered: run-id derivation (CLI, AWS Batch portal, EKS, local) and the refusals (exit 64: a run id of another job,
a mismatched job name, array children, a reused EKS Job name); output rendering; the conditional put, its 412 and 409
paths and the index month; exit-code pass-through; failure collection, periodic sync and the soft deadline (124);
platform SIGTERM (143); redaction of both streams and of every record; heartbeat, progress, metrics and the result;
``status.json`` on every path; log parts per attempt; the three dispatch styles and the entrypoint override; degraded
mode without an S3 client or without conditional puts; the shim's fallback for a broken Python, ``-I`` against
``PYTHONPATH``, and the self-test.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
JOB_LAYER = REPO / "edh-on-aws" / "catalog" / "job-layer"
WRAPPER = JOB_LAYER / "pai_run.py"
RECORDS = "pai-test-run-records"
OUTPUTS = "pai-test-checkpoints"
JOB_ID = "00000000-1111-4222-8333-aaaabbbbcccc"
OTHER_JOB_ID = "99999999-1111-4222-8333-ddddeeeeffff"
RUN_ID = "isaac-lab-ppo-261218-091205-7f3a"
QUEUE = "arn:aws:batch:eu-west-1:111122223333:job-queue/pai-dev-isaac-lab"
DEFINITION = "arn:aws:batch:eu-west-1:111122223333:job-definition/pai-dev-isaac-lab-ppo:4"
POSIX = os.name == "posix"
pytestmark = pytest.mark.skipif(not POSIX, reason="the run contract runs in Linux containers")


def load_wrapper():
    """The wrapper as a module, compiled from source so that no bytecode lands next to the layer's files."""
    module = types.ModuleType("pai_run_under_test")
    module.__file__ = str(WRAPPER)
    sys.modules[module.__name__] = module
    exec(compile(WRAPPER.read_text(encoding="utf-8"), str(WRAPPER), "exec"), module.__dict__)
    return module


pr = load_wrapper()

FAKE_AWS = r'''
import json, os, shutil, sys

root = os.environ["FAKE_AWS_ROOT"]
args = sys.argv[1:]
with open(os.path.join(root, "calls.jsonl"), "a") as log:
    log.write(json.dumps(args) + "\n")


def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default


def fail(code, operation):
    sys.stderr.write("\nAn error occurred (%s) when calling the %s operation: refused\n" % (code, operation))
    sys.exit(254)


def denied(bucket, key, operation):
    path = os.path.join(root, "deny.json")
    if not os.path.exists(path):
        return False
    for rule in json.load(open(path)):
        if rule.get("op") in (None, operation) and rule["bucket"] == bucket and key.startswith(rule.get("prefix", "")):
            return True
    return False


def target(bucket, key):
    return os.path.join(root, "s3", bucket, *key.split("/"))


if args[:1] == ["--version"]:
    print("aws-cli/2.22.0 Python/3.12.6 Linux/6.1 exe/x86_64")
    sys.exit(0)
if args[:2] == ["s3api", "put-object"] and "--generate-cli-skeleton" in args:
    skeleton = {"Bucket": "", "Key": "", "Body": ""}
    if not os.path.exists(os.path.join(root, "no-conditional")):
        skeleton["IfNoneMatch"] = ""
    print(json.dumps(skeleton))
    sys.exit(0)
if args[:2] == ["s3api", "put-object"]:
    bucket, key, body = opt("--bucket"), opt("--key"), opt("--body")
    if denied(bucket, key, "put"):
        fail("AccessDenied", "PutObject")
    counter = os.path.join(root, "conflicts")
    if "--if-none-match" in args and os.path.exists(counter):
        left = int(open(counter).read() or 0)
        if left > 0:
            open(counter, "w").write(str(left - 1))
            fail("ConditionalRequestConflict", "PutObject")
    path = target(bucket, key)
    if "--if-none-match" in args and os.path.exists(path):
        fail("PreconditionFailed", "PutObject")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    shutil.copyfile(body, path)
    print(json.dumps({"ETag": "\"x\""}))
    sys.exit(0)
if args[:2] == ["s3api", "get-object"]:
    bucket, key, out = opt("--bucket"), opt("--key"), args[-1]
    if denied(bucket, key, "get"):
        fail("AccessDenied", "GetObject")
    path = target(bucket, key)
    if not os.path.exists(path):
        fail("NoSuchKey", "GetObject")
    shutil.copyfile(path, out)
    print("{}")
    sys.exit(0)
if args[:2] == ["s3", "cp"]:
    source, dest = args[2], args[3]
    bucket, key = dest[len("s3://"):].split("/", 1)
    if denied(bucket, key, "put"):
        fail("AccessDenied", "PutObject")
    path = target(bucket, key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    shutil.copyfile(source, path)
    sys.exit(0)
if args[:2] == ["s3api", "list-objects-v2"]:
    bucket, prefix, limit = opt("--bucket"), opt("--prefix"), int(opt("--max-items", "1000"))
    base, found = os.path.join(root, "s3", bucket), []
    for folder, dirs, files in os.walk(base):
        for name in files:
            path = os.path.join(folder, name)
            key = os.path.relpath(path, base).replace(os.sep, "/")
            if key.startswith(prefix):
                found.append({"Key": key, "Size": os.path.getsize(path)})
    found.sort(key=lambda item: item["Key"])
    answer = {"Contents": found[:limit]}
    if len(found) > limit:
        answer["NextToken"] = "more"
    print(json.dumps(answer))
    sys.exit(0)
if args[:2] == ["batch", "describe-jobs"]:
    if os.path.exists(os.path.join(root, "deny-batch")):
        fail("AccessDeniedException", "DescribeJobs")
    path = os.path.join(root, "batch", opt("--jobs") + ".json")
    print(json.dumps({"jobs": [json.load(open(path))] if os.path.exists(path) else []}))
    sys.exit(0)
sys.stderr.write("fake aws: unsupported %r\n" % (args,))
sys.exit(252)
'''


# ----------------------------------------------------------------------------------------------- the test bed

class Bed:
    """A temporary folder with a fake ``aws`` on PATH, its object store and the wrapper's entrypoint record."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.root = tmp / "aws"
        self.bin = tmp / "bin"
        self.root.mkdir()
        self.bin.mkdir()
        (tmp / "fake_aws.py").write_text(FAKE_AWS)
        self.tool("aws", f'#!/bin/sh\nexec "{sys.executable}" -I "{tmp / "fake_aws.py"}" "$@"\n')
        self.entrypoint_file = tmp / "entrypoint.json"
        self.marker = tmp / "workload-ran"

    def tool(self, name: str, text: str) -> Path:
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def env(self, extra: dict | None = None, with_aws: bool = True) -> dict:
        path = (f"{self.bin}:" if with_aws else "") + "/usr/bin:/bin"
        env = {"PATH": path, "FAKE_AWS_ROOT": str(self.root), "HOME": str(self.tmp), "PAI_BACKEND": "batch"}
        for key, value in (extra or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return env

    def argv(self, args, flags=("-I", "-S"), python=None) -> list:
        return [python or sys.executable, *flags, str(WRAPPER), "--entrypoint-file", str(self.entrypoint_file),
                "--run", "--", *args]

    def run(self, contract, args, extra=None, entrypoint=None, with_aws=True, timeout=90, flags=("-I", "-S"),
            python=None):
        self.entrypoint_file.write_text(json.dumps({"Entrypoint": entrypoint, "Cmd": None, "WorkingDir": "",
                                                    "User": ""}))
        env = self.env(extra, with_aws)
        if contract is not None:
            env["PAI_RUN_CONTRACT"] = contract if isinstance(contract, str) else json.dumps(contract)
        return subprocess.run(self.argv(args, flags, python), env=env, capture_output=True, text=True,
                              timeout=timeout)

    def s3(self, bucket: str, key: str) -> Path:
        return self.root / "s3" / bucket / key

    def record(self, rel: str) -> dict:
        return json.loads(self.s3(RECORDS, "v1/" + rel).read_text())

    def keys(self, bucket: str) -> list:
        base = self.root / "s3" / bucket
        return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()) if base.exists() else []

    def calls(self) -> list:
        path = self.root / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def job(self, job_id=JOB_ID, name=RUN_ID, owner="jdoe", timeout=1800):
        doc = {"jobId": job_id, "jobName": name, "jobQueue": QUEUE, "jobDefinition": DEFINITION,
               "tags": {"edh:JobOwner": owner, "edh:ClusterId": "edh-test1"}, "retryStrategy": {"attempts": 2},
               "container": {"image": "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:"
                                      + "ab" * 32}}
        if timeout is not None:
            doc["timeout"] = {"attemptDurationSeconds": timeout}
        (self.root / "batch").mkdir(exist_ok=True)
        (self.root / "batch" / f"{job_id}.json").write_text(json.dumps(doc))

    def deny(self, *rules):
        (self.root / "deny.json").write_text(json.dumps(list(rules)))

    def workload(self, body: str) -> list:
        """A Python workload that marks that it ran."""
        script = self.tmp / f"workload-{len(list(self.tmp.glob('workload-*.py')))}.py"
        script.write_text(f"import os, sys, time\nopen({str(self.marker)!r}, 'a').write('ran\\n')\n{body}\n")
        return [sys.executable, "-I", str(script)]


@pytest.fixture
def bed(tmp_path) -> Bed:
    return Bed(tmp_path)


def contract(entry="isaac-lab-ppo", records=f"s3://{RECORDS}/v1", bucket=OUTPUTS, collect=(), **extra) -> dict:
    doc = {"v": 1, "entry": entry, "records": records,
           "outputs": {"bucket": bucket, "base": f"edh-runs/{entry}",
                       "env": {"CHECKPOINT_BUCKET": "{outputs.bucket}", "CHECKPOINT_PREFIX": "{outputs.prefix}",
                               "RESULTS_S3_URI": "{outputs.uri}/results"},
                       "local_dir": None},
           "collect_on_failure": list(collect),
           "observe": {"progress": r"Learning iteration\s+(?P<current>[0-9]+)/(?P<total>[0-9]+)",
                       "metrics": {"log_pattern": r"Mean reward:\s+(?P<mean_reward>-?[0-9.]+)", "file": None,
                                   "format": None, "result": "iteration {current}/{total}, mean reward {mean_reward}"}},
           "record_env": ["TASK", "NUM_ENVS"], "entrypoint": None, "log_sync_seconds": None,
           "upload_grace_seconds": None, "max_runtime_s": 28800, "default_runtime_s": 1800, "startup_s": 900}
    outputs = extra.pop("outputs", None)
    if outputs:
        doc["outputs"].update(outputs)
    doc.update(extra)
    return doc


def cli_env(**extra) -> dict:
    env = {"PAI_RUN_ID": RUN_ID, "AWS_BATCH_JOB_ID": JOB_ID, "AWS_BATCH_JOB_ATTEMPT": "1",
           "PAI_CATALOG": "v1/1/0123456789ab", "PAI_EDH_TIMEOUT_SECONDS": "1800", "TASK": "Isaac-Velocity-Flat-G1-v0",
           "PAI_RUN_META": json.dumps({"v": 1, "cli": "0.2.0", "git": "0123456789ab", "dirty": False,
                                       "preset": "smoke", "parents": [], "pipeline": None, "step": None,
                                       "label": "first", "by": "jdoe", "submitted": "2026-12-18T09:12:05Z"})}
    env.update(extra)
    return env


# ----------------------------------------------------------------------------------------------- the normal path

def test_without_a_contract_the_original_entrypoint_runs_unchanged(bed):
    entry = bed.tool("entrypoint.sh", '#!/bin/sh\necho "original:$*:${PAI_RUN_ID:-none}"\n')
    result = bed.run(None, ["batch-train", "x"], entrypoint=[str(entry)])
    assert result.returncode == 0 and result.stdout == "original:batch-train x:none\n"
    assert bed.calls() == [] and "PAI_RUN" not in result.stderr


def test_a_cli_run_on_aws_batch_leaves_record_index_status_heartbeat_and_logs(bed):
    bed.job()
    upload = ("import subprocess\n"
              f"path = {str(bed.tmp / 'model.pt')!r}\n"
              "open(path, 'w').write('w' * 100)\n"
              "dest = 's3://%s/%s/model_9.pt' % (os.environ['CHECKPOINT_BUCKET'], os.environ['CHECKPOINT_PREFIX'])\n"
              "subprocess.run(['aws', 's3', 'cp', path, dest], check=True)\n"
              "print('Learning iteration 9/10'); print('Mean reward: 0.42')\n"
              "print('env', os.environ['PAI_RUN_ID'], os.environ['RESULTS_S3_URI'], os.environ['PYTHONUNBUFFERED'])")
    result = bed.run(contract(), bed.workload(upload), cli_env())
    assert result.returncode == 0, result.stderr
    prefix = f"edh-runs/isaac-lab-ppo/{RUN_ID}"
    assert result.stderr.splitlines()[0] == (f"PAI_RUN {RUN_ID} entry=isaac-lab-ppo outputs=s3://{OUTPUTS}/{prefix}/ "
                                             f"records=s3://{RECORDS}/v1/runs/isaac-lab-ppo/{RUN_ID}/")
    assert f"env {RUN_ID} s3://{OUTPUTS}/{prefix}/results 1" in result.stdout
    run = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/run.json")
    assert run["schema"] == "pai.edh.run/v1" and run["run_id"] == RUN_ID
    assert run["owner"] == {"user": "jdoe", "verified": True, "source": "edh-tag"}
    assert run["entry"] == {"id": "isaac-lab-ppo", "version": 1, "digest": "0123456789ab", "origin": "unknown"}
    assert run["backend"] == {"kind": "batch", "definition_arn": DEFINITION, "revision": 4,
                              "queue": "pai-dev-isaac-lab"}
    assert run["edh"]["job_id"] == JOB_ID and run["edh"]["cluster_id"] == "edh-test1"
    assert run["source"] == {"tool": "cli", "cli_version": "0.2.0", "git_commit": "0123456789ab", "dirty": False}
    assert run["settings"] == {"TASK": "Isaac-Velocity-Flat-G1-v0"} and run["label"] == "first"
    assert run["limits"]["max_runtime_s"] == 1800 and run["limits"]["attempts"] == 2
    assert run["outputs"]["uri"] == f"s3://{OUTPUTS}/{prefix}/"
    status = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/status.json")
    assert status["state"] == "succeeded" and status["exit_code"] == 0 and status["kind"] is None
    assert status["result"] == "iteration 9/10, mean reward 0.42"
    assert status["metrics"] == {"mean_reward": "0.42"} and "progress" not in status
    assert status["outputs"]["manifest"] == [{"key": "model_9.pt", "size": 100}]
    assert status["outputs"]["total_bytes"] == 100 and status["outputs"]["partial"] is False
    assert status["budget"] == {"seconds": 1800, "source": "PAI_EDH_TIMEOUT_SECONDS", "grace_s": 180}
    assert status["wrapper"] == {"version": "1", "s3_client": "awscli", "degraded": False}
    month = run["created_at"][:7]
    index = bed.record(f"index/{month}/isaac-lab-ppo/{RUN_ID}.json")
    assert index["state"] == "succeeded" and index["owner"] == {"user": "jdoe", "verified": True}
    assert index["source"] == "cli" and index["result"] == status["result"]
    heartbeat = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/heartbeat.json")
    assert heartbeat["run_id"] == RUN_ID and heartbeat["attempt"] == "1"
    assert heartbeat["progress"] == {"current": 9, "total": 10, "percent": 90}, "the last heartbeat is the final one"
    log = bed.s3(RECORDS, f"v1/logs/isaac-lab-ppo/{RUN_ID}/part-1-00001.log").read_text()
    assert log.startswith(f"PAI_RUN {RUN_ID} entry=isaac-lab-ppo") and "Mean reward: 0.42" in log
    assert f"PAI_RUN_END {RUN_ID} state=succeeded exit=0" in log
    puts = [c for c in bed.calls() if c[:2] == ["s3api", "put-object"] and "--key" in c
            and c[c.index("--key") + 1].endswith("run.json")]
    assert len(puts) == 1 and "--if-none-match" in puts[0], "run.json is written once, conditionally"


def test_a_portal_run_derives_its_run_id_from_the_batch_job(bed):
    bed.job(name="jdoe-ppo-01")
    result = bed.run(contract(), bed.workload('print("id", os.environ["PAI_RUN_ID"], os.environ["CHECKPOINT_PREFIX"])'),
                     {"AWS_BATCH_JOB_ID": JOB_ID})
    assert result.returncode == 0, result.stderr
    run_id = "isaac-lab-ppo-j000000001111"
    assert f"id {run_id} edh-runs/isaac-lab-ppo/{run_id}" in result.stdout
    run = bed.record(f"runs/isaac-lab-ppo/{run_id}/run.json")
    assert run["source"]["tool"] == "portal" and run["owner"]["source"] == "edh-tag"
    status = bed.record(f"runs/isaac-lab-ppo/{run_id}/status.json")
    assert status["budget"]["seconds"] == 1800 and status["budget"]["source"] == "execution-timeout"


def test_a_run_id_that_differs_from_the_batch_job_name_is_refused(bed):
    bed.job(name="someone-else")
    result = bed.run(contract(), bed.workload("pass"), cli_env())
    assert result.returncode == 64
    assert f"PAI_RUN_REFUSED PAI_RUN_ID {RUN_ID} differs from the Batch job name someone-else" in result.stderr
    assert not bed.marker.exists() and bed.keys(RECORDS) == []


def test_an_array_child_is_refused_and_nothing_runs(bed):
    result = bed.run(contract(), bed.workload("pass"), cli_env(AWS_BATCH_JOB_ARRAY_INDEX="0"))
    assert result.returncode == 64
    assert ("PAI_RUN_REFUSED array jobs are not supported for catalog entries; leave Array size empty"
            in result.stderr)
    assert not bed.marker.exists() and bed.keys(RECORDS) == [] and bed.calls() == []


def test_a_run_id_held_by_another_job_is_refused_before_the_workload_starts(bed):
    bed.job()
    existing = bed.s3(RECORDS, f"v1/runs/isaac-lab-ppo/{RUN_ID}/run.json")
    existing.parent.mkdir(parents=True)
    existing.write_text(json.dumps({"run_id": RUN_ID, "edh": {"job_id": OTHER_JOB_ID},
                                    "created_at": "2026-12-18T08:00:00Z"}))
    before = existing.read_text()
    result = bed.run(contract(), bed.workload("pass"), cli_env())
    assert result.returncode == 64
    assert f"PAI_RUN_CONFLICT run id {RUN_ID} is already used by another job; nothing ran" in result.stderr
    assert not bed.marker.exists() and existing.read_text() == before
    assert bed.keys(RECORDS) == [f"v1/runs/isaac-lab-ppo/{RUN_ID}/run.json"], "no status, index or log written"


def test_a_retry_attempt_continues_and_keeps_the_start_month(bed):
    bed.job()
    existing = bed.s3(RECORDS, f"v1/runs/isaac-lab-ppo/{RUN_ID}/run.json")
    existing.parent.mkdir(parents=True)
    existing.write_text(json.dumps({"run_id": RUN_ID, "edh": {"job_id": JOB_ID},
                                    "created_at": "2026-11-30T23:50:00Z"}))
    result = bed.run(contract(), bed.workload('print("second attempt")'), cli_env(AWS_BATCH_JOB_ATTEMPT="2"))
    assert result.returncode == 0, result.stderr
    assert bed.record(f"index/2026-11/isaac-lab-ppo/{RUN_ID}.json")["state"] == "succeeded"
    assert not [k for k in bed.keys(RECORDS) if k.startswith("v1/index/2026-12")]
    assert bed.s3(RECORDS, f"v1/logs/isaac-lab-ppo/{RUN_ID}/part-2-00001.log").is_file()
    assert bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/status.json")["attempt"] == 2


def test_a_concurrent_write_is_retried(bed):
    bed.job()
    (bed.root / "conflicts").write_text("2")
    result = bed.run(contract(), bed.workload("pass"), cli_env())
    assert result.returncode == 0, result.stderr
    conditional = [c for c in bed.calls() if "--if-none-match" in c]
    assert len(conditional) == 3 and bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/run.json")["run_id"] == RUN_ID


# ----------------------------------------------------------------------------------------------- failures and deadlines

def test_a_failed_run_uploads_the_declared_outputs_to_partial(bed):
    bed.job()
    collect = bed.tmp / "checkpoints"
    body = (f'os.makedirs("{collect}/rsl_rl/run", exist_ok=True)\n'
            f'open("{collect}/rsl_rl/run/model_3.pt", "w").write("m" * 10)\n'
            f'os.symlink("/etc/hosts", "{collect}/link")\n'
            'print("CUDA out of memory"); sys.exit(3)')
    result = bed.run(contract(collect=[str(collect)]), bed.workload(body), cli_env())
    assert result.returncode == 3, result.stderr
    prefix = f"edh-runs/isaac-lab-ppo/{RUN_ID}"
    partial = f"{prefix}/partial{collect}/rsl_rl/run/model_3.pt"
    assert bed.keys(OUTPUTS) == [partial], "regular files only; the symbolic link is not followed"
    status = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/status.json")
    assert status["state"] == "failed" and status["exit_code"] == 3 and status["kind"] == "exit-code"
    assert status["outputs"]["partial"] is True
    assert status["outputs"]["manifest"] == [{"key": f"partial{collect}/rsl_rl/run/model_3.pt", "size": 10}]
    assert bed.record(f"index/{status['timings']['started_at'][:7]}/isaac-lab-ppo/{RUN_ID}.json")["state"] == "failed"


def test_the_periodic_sync_copies_only_changed_files(bed):
    bed.job()
    collect = bed.tmp / "out"
    body = (f'os.makedirs("{collect}", exist_ok=True)\n'
            f'open("{collect}/a.bin", "w").write("a")\nopen("{collect}/b.bin", "w").write("b")\n'
            'time.sleep(1.7)\n'
            f'open("{collect}/b.bin", "a").write("bb")\n'
            'time.sleep(1.7)')
    result = bed.run(contract(collect=[str(collect)], sync_interval_seconds=1), bed.workload(body), cli_env())
    assert result.returncode == 0, result.stderr
    copies = [c[2] for c in bed.calls() if c[:2] == ["s3", "cp"]]
    assert copies.count(f"{collect}/a.bin") == 1 and copies.count(f"{collect}/b.bin") == 2
    assert bed.s3(OUTPUTS, f"edh-runs/isaac-lab-ppo/{RUN_ID}/partial{collect}/b.bin").read_text() == "bbb"


def test_the_soft_deadline_keeps_the_outputs_and_exits_124(bed):
    bed.job()
    collect = bed.tmp / "ckpt"
    body = (f'os.makedirs("{collect}", exist_ok=True)\nopen("{collect}/checkpoint-5.bin", "w").write("c")\n'
            'print("Learning iteration 5/100", flush=True)\n'
            'while True:\n    time.sleep(0.1)')
    started = time.monotonic()
    result = bed.run(contract(collect=[str(collect)], upload_grace_seconds=3), bed.workload(body),
                     cli_env(PAI_EDH_TIMEOUT_SECONDS="6"))
    assert result.returncode == 124, result.stderr
    assert time.monotonic() - started < 30
    assert f"PAI_RUN_DEADLINE {RUN_ID}" in result.stderr
    status = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/status.json")
    assert status["state"] == "timed-out" and status["kind"] == "timeout" and status["exit_code"] == 124
    assert status["outputs"]["partial"] is True
    assert bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/heartbeat.json")["progress"]["current"] == 5
    assert status["budget"] == {"seconds": 6, "source": "PAI_EDH_TIMEOUT_SECONDS", "grace_s": 3}
    assert bed.s3(OUTPUTS, f"edh-runs/isaac-lab-ppo/{RUN_ID}/partial{collect}/checkpoint-5.bin").is_file()


def test_an_empty_portal_execution_timeout_means_the_portal_preset(bed):
    bed.job(name="jdoe-smoke", timeout=86400)
    result = bed.run(contract(default_runtime_s=4, upload_grace_seconds=2),
                     bed.workload("while True:\n    time.sleep(0.1)"), {"AWS_BATCH_JOB_ID": JOB_ID})
    assert result.returncode == 124, result.stderr
    status = bed.record("runs/isaac-lab-ppo/isaac-lab-ppo-j000000001111/status.json")
    assert status["budget"] == {"seconds": 4, "source": "default-runtime", "grace_s": 2}


def test_a_platform_sigterm_writes_cancelled_and_exits_143(bed):
    bed.job()
    collect = bed.tmp / "c"
    collect.mkdir()
    (collect / "big.bin").write_text("x")
    body = ('import signal\nsignal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n'
            'print("started", flush=True)\nwhile True:\n    time.sleep(0.1)')
    bed.entrypoint_file.write_text(json.dumps({"Entrypoint": None}))
    env = bed.env(cli_env())
    env["PAI_RUN_CONTRACT"] = json.dumps(contract(collect=[str(collect)]))
    child = subprocess.Popen(bed.argv(bed.workload(body)), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True)
    deadline = time.monotonic() + 30
    while not bed.marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)
    child.send_signal(signal.SIGTERM)
    out, err = child.communicate(timeout=60)
    assert child.returncode == 143, err
    status = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/status.json")
    assert status["state"] == "cancelled" and status["kind"] == "cancelled" and status["exit_code"] == 143
    assert not [c for c in bed.calls() if c[:2] == ["s3", "cp"]], "no large uploads on a cancel"
    assert f"PAI_RUN_END {RUN_ID} state=cancelled" in err


# ----------------------------------------------------------------------------------------------- redaction

def test_both_streams_are_redacted_on_the_console_and_in_every_record(bed):
    bed.job()
    # The secret-looking values are assembled at run time, so that no literal one sits in the repository.
    body = ('akid = "AKIA" + "Q" * 16\nhf = "hf_" + "abcdefghij" * 3 + "XYZW"\nedh = "edh_" + "T" * 48\n'
            'pem = "-----BEGIN " + "PRIVATE KEY-----"\n'
            'print("key", akid, "token=" + hf)\n'
            'print("Authorization: Bearer " + "Z" * 30, file=sys.stderr)\n'
            'print(pem); print("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"); print("-----END " + "PRIVATE KEY-----")\n'
            'print("x-edh-token: " + edh, file=sys.stderr)\n'
            'print("after the block")')
    secrets = ["AKIA" + "Q" * 16, "hf_" + "abcdefghij" * 3 + "XYZW", "edh_" + "T" * 48, "Z" * 30,
               "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"]
    result = bed.run(contract(), bed.workload(body), cli_env(TASK="password=" + "s3cr3t" * 3))
    assert result.returncode == 0, result.stderr
    texts = {"stdout": result.stdout, "stderr": result.stderr}
    for key in bed.keys(RECORDS):
        texts[key] = bed.s3(RECORDS, key).read_text()
    for name, text in texts.items():
        for secret in secrets + ["s3cr3t" * 3]:
            assert secret not in text, (name, secret)
    assert "[REDACTED]" in result.stdout and "[REDACTED]" in result.stderr and "after the block" in result.stdout
    log = bed.s3(RECORDS, f"v1/logs/isaac-lab-ppo/{RUN_ID}/part-1-00001.log").read_text()
    assert log.count("[REDACTED]") >= 5
    assert bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/run.json")["settings"]["TASK"] == "password=[REDACTED]"


def test_the_redaction_rules():
    hf = "hf_" + "abcdefghij" * 3 + "XY"
    assert pr.redact_text("token=" + hf) == "token=[REDACTED]"
    assert pr.redact_text('{"token": "a b c"}') == '{"token": "[REDACTED]"}'
    assert pr.redact_text("https://h/p?token=abc&x=1") == "https://h/p?token=[REDACTED]&x=1"
    for kept in ("max_new_tokens=512", "num_tokens: 100", "tokenizer: loaded", "secret_name=hf-token",
                 "Found credentials in environment variables.", "Learning iteration 9/10",
                 "HF_TOKEN_SECRET_ID=arn:aws:secretsmanager:eu-west-1:111122223333:secret:hf-token"):
        assert pr.redact_text(kept) == kept, kept
    redactor = pr.LineRedactor()
    lines = ["a", "-----BEGIN RSA " + "PRIVATE KEY-----", "MIIE", "-----END RSA " + "PRIVATE KEY-----", "b"]
    assert [redactor(line) for line in lines] == ["a", "[REDACTED]", "[REDACTED]", "[REDACTED]", "b"]


# ----------------------------------------------------------------------------------------------- dispatch

def test_the_dispatch_styles_and_the_entrypoint_override(bed):
    local = contract(records=f"file://{bed.tmp}/records", bucket=None)
    env = {"PAI_BACKEND": "local", "PAI_RUN_ID": "gpu-check-1"}
    bed.tool("batch-train", "#!/bin/sh\necho isaac-lab-batch-train\n")
    n17 = bed.tool("entrypoint-n17.sh", '#!/bin/sh\nif [ "$(basename -- "${1:-}")" = "batch-train" ]; then '
                                        'echo n17-batch; else echo n17-sagemaker; fi\n')
    n16 = bed.tool("entrypoint-n16.sh", '#!/bin/sh\nif [ "$1" = "batch-train" ]; then echo n16-batch; '
                                        'else echo n16-sagemaker; fi\n')
    cases = [
        (None, ["batch-train"], local, "isaac-lab-batch-train"),                 # ENTRYPOINT [], command on PATH
        ([str(n17)], ["/opt/ml/code/batch-train"], local, "n17-batch"),           # basename dispatch
        ([str(n16)], ["batch-train"], local, "n16-batch"),                        # exact-string dispatch
        (None, ["/bin/sh", "-c", "echo arena-cmd"], local, "arena-cmd"),          # the whole job in CMD
        ([str(n17)], ["echo override-ran"], dict(local, entrypoint=["/bin/sh", "-c"]), "override-ran"),
    ]
    for index, (entrypoint, args, doc, expected) in enumerate(cases):
        env["PAI_RUN_ID"] = f"gpu-check-{index}"
        result = bed.run(doc, args, env, entrypoint=entrypoint)
        assert result.returncode == 0 and result.stdout.strip().splitlines()[-1] == expected, (index, result)
        assert "n17-sagemaker" not in result.stdout


def test_a_local_run_keeps_records_in_a_folder_and_sets_no_output_variables(bed):
    folder = bed.tmp / "run" / "record"
    result = bed.run(contract(entry="gpu-check", records=f"file://{folder}", bucket=None),
                     bed.workload('print("prefix", os.environ.get("CHECKPOINT_PREFIX", "unset"))'),
                     {"PAI_BACKEND": "local", "PAI_RUN_ID": "gpu-check-261218-091205-0a1b", "USER": "jdoe"},
                     with_aws=False)
    assert result.returncode == 0, result.stderr
    assert "prefix unset" in result.stdout
    assert f"records=file://{folder}/v1/runs/gpu-check/gpu-check-261218-091205-0a1b/" in result.stderr
    run = json.loads((folder / "v1/runs/gpu-check/gpu-check-261218-091205-0a1b/run.json").read_text())
    assert run["source"]["tool"] == "local" and run["owner"] == {"user": "jdoe", "verified": False,
                                                                 "source": "local"}
    assert (folder / "v1/logs/gpu-check/gpu-check-261218-091205-0a1b/part-1-00001.log").is_file()
    assert json.loads((folder / "v1/runs/gpu-check/gpu-check-261218-091205-0a1b/status.json").read_text())[
        "state"] == "succeeded"


def test_a_missing_command_still_writes_the_status(bed):
    bed.job()
    result = bed.run(contract(), ["/nonexistent/command"], cli_env())
    assert result.returncode == 127
    status = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/status.json")
    assert status["state"] == "failed" and status["exit_code"] == 127 and "command not found" in status["reason"]


def test_large_output_is_split_into_parts(bed):
    folder = bed.tmp / "rec"
    body = 'sys.stdout.write(("x" * 1023 + "\\n") * 9216)'
    result = bed.run(contract(entry="gpu-check", records=f"file://{folder}", bucket=None), bed.workload(body),
                     {"PAI_BACKEND": "local", "PAI_RUN_ID": "gpu-check-big"})
    assert result.returncode == 0
    parts = sorted((folder / "v1/logs/gpu-check/gpu-check-big").glob("part-1-*.log"))
    assert len(parts) >= 2 and parts[0].name == "part-1-00001.log"
    assert sum(p.stat().st_size for p in parts) >= 9 * 1024 * 1024
    status = json.loads((folder / "v1/runs/gpu-check/gpu-check-big/status.json").read_text())
    assert status["logs"]["parts"] == len(parts)


# ----------------------------------------------------------------------------------------------- EKS

def eks_env(uid="0f7a1d2e-uid-one", pod="isaac-lab-ppo-261218-091205-7f3a-x7k2p") -> dict:
    return {"PAI_BACKEND": "eks", "PAI_EDH_JOB": RUN_ID, "PAI_EDH_OWNER": "jdoe", "PAI_EDH_JOB_UID": uid,
            "HOSTNAME": pod, "PAI_CATALOG": "v1/1/0123456789ab"}


def test_an_eks_job_name_reused_by_another_job_is_refused(bed):
    existing = bed.s3(RECORDS, f"v1/runs/isaac-lab-ppo/{RUN_ID}/run.json")
    existing.parent.mkdir(parents=True)
    existing.write_text(json.dumps({"run_id": RUN_ID, "edh": {"k8s_job": RUN_ID, "k8s_job_uid": "earlier-job-uid"},
                                    "created_at": "2026-12-17T08:00:00Z"}))
    result = bed.run(contract(), bed.workload("pass"), eks_env())
    assert result.returncode == 64 and "PAI_RUN_CONFLICT" in result.stderr and not bed.marker.exists()


def test_an_eks_replacement_pod_continues_with_its_own_log_parts(bed):
    assert bed.run(contract(), bed.workload("pass"), eks_env()).returncode == 0
    run = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/run.json")
    assert run["owner"] == {"user": "jdoe", "verified": True, "source": "edh-label"}
    assert run["edh"]["k8s_job"] == RUN_ID and run["edh"]["k8s_job_uid"] == "0f7a1d2e-uid-one"
    result = bed.run(contract(), bed.workload('print("replacement")'), eks_env(pod=f"{RUN_ID}-q9w8e"))
    assert result.returncode == 0, result.stderr
    assert bed.s3(RECORDS, f"v1/logs/isaac-lab-ppo/{RUN_ID}/part-x7k2p-00001.log").is_file()
    assert bed.s3(RECORDS, f"v1/logs/isaac-lab-ppo/{RUN_ID}/part-q9w8e-00001.log").is_file()


# ----------------------------------------------------------------------------------------------- degraded mode

def test_without_an_s3_client_the_workload_runs_degraded(bed):
    result = bed.run(contract(), bed.workload('print("trained"); sys.exit(5)'), cli_env(), with_aws=False)
    assert result.returncode == 5 and "trained" in result.stdout
    assert "PAI_RUN_DEGRADED no S3 client" in result.stderr and bed.keys(RECORDS) == []


def test_a_client_without_conditional_puts_writes_no_records(bed):
    (bed.root / "no-conditional").write_text("")
    bed.job()
    result = bed.run(contract(), bed.workload('print("trained")'), cli_env())
    assert result.returncode == 0 and "has no conditional puts" in result.stderr
    assert bed.keys(RECORDS) == [] and not [c for c in bed.calls() if c[:2] == ["s3api", "put-object"]
                                            and "--generate-cli-skeleton" not in c]


def test_access_denied_on_the_records_is_fail_open(bed):
    bed.job()
    bed.deny({"bucket": RECORDS})
    result = bed.run(contract(), bed.workload('print("trained"); sys.exit(2)'), cli_env())
    assert result.returncode == 2 and "trained" in result.stdout
    assert "PAI_RUN_DEGRADED the run records are not writable (AccessDenied)" in result.stderr


def test_describe_jobs_denied_leaves_the_owner_unverified(bed):
    (bed.root / "deny-batch").write_text("")
    result = bed.run(contract(), bed.workload("pass"), cli_env())
    assert result.returncode == 0, result.stderr
    run = bed.record(f"runs/isaac-lab-ppo/{RUN_ID}/run.json")
    assert run["owner"] == {"user": "jdoe", "verified": False, "source": "claimed"}


def test_an_invalid_contract_runs_the_workload_without_it(bed):
    result = bed.run("{not json", bed.workload('print("ran")'), cli_env())
    assert result.returncode == 0 and "ran" in result.stdout
    assert "PAI_RUN_DEGRADED invalid PAI_RUN_CONTRACT" in result.stderr and bed.calls() == []
    result = bed.run(json.dumps({"v": 2}), bed.workload('print("ran")'), cli_env())
    assert result.returncode == 0 and "unsupported contract version" in result.stderr


def test_a_nested_pai_run_does_not_wrap_twice(bed):
    result = bed.run(contract(), bed.workload('print("inner")'), cli_env(PAI_RUN_ACTIVE="1"))
    assert result.returncode == 0 and "inner" in result.stdout and bed.calls() == []


# ----------------------------------------------------------------------------------------------- self-test

def test_the_self_test(bed):
    bed.entrypoint_file.write_text(json.dumps({"Entrypoint": ["/bin/sh"], "Cmd": None}))
    argv = [sys.executable, "-I", "-S", str(WRAPPER), "--entrypoint-file", str(bed.entrypoint_file), "--self-test"]
    result = subprocess.run(argv, env=bed.env(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout
    lines = result.stdout.splitlines()
    assert lines[0].startswith("PAI_RUN_SELFTEST python ok ") and "(isolated)" in lines[0]
    assert lines[1] == "PAI_RUN_SELFTEST s3-client ok awscli 2.22.0 (conditional puts supported)"
    assert lines[2] == "PAI_RUN_SELFTEST entrypoint ok entrypoint /bin/sh" and lines[-1].endswith("result ok")
    (bed.root / "no-conditional").write_text("")
    bed.entrypoint_file.write_text(json.dumps({"Entrypoint": ["/nonexistent/entrypoint.sh"]}))
    result = subprocess.run(argv, env=bed.env(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 1 and "conditional puts not supported" in result.stdout
    assert "does not resolve" in result.stdout and result.stdout.splitlines()[-1].endswith("result fail")


# ----------------------------------------------------------------------------------------------- record schemas

BUDGET_SOURCES = ["PAI_EDH_TIMEOUT_SECONDS", "execution-timeout", "default-runtime", "max-runtime", "none"]


def schema_registry():
    """The catalog's own validator over edh-on-aws/catalog/schema, with the two fields the run contract writes that
    the published schemas may not list yet: the EKS Job UID in run.json (the identity of the run-id check) and the
    run's time budget in status.json."""
    folder = REPO / "edh-on-aws" / "catalog" / "schema"
    try:
        from pai.edh.catalog.schema import Registry
    except ImportError:
        pytest.skip("the catalog's schema validator is not in this checkout")
    if not (folder / "run-status.v1.schema.json").is_file():
        pytest.skip("the record schemas are not in this checkout")
    registry = Registry.from_dir(folder)
    run = registry.documents["urn:pai:edh:run-v1"]
    run["properties"]["edh"]["properties"].setdefault("k8s_job_uid", {"type": ["string", "null"], "maxLength": 128})
    registry.documents["urn:pai:edh:run-status-v1"]["properties"].setdefault("budget", {
        "type": "object", "additionalProperties": False,
        "properties": {"seconds": {"type": ["integer", "null"], "minimum": 1}, "source": {"enum": BUDGET_SOURCES},
                       "grace_s": {"type": ["integer", "null"], "minimum": 0}}})
    return registry


def check_records(registry, root: Path) -> int:
    checked = 0
    for path in sorted(root.rglob("*.json")):
        ref = {"run.json": "urn:pai:edh:run-v1", "status.json": "urn:pai:edh:run-status-v1"}.get(path.name)
        if "/index/" in str(path):
            ref = "urn:pai:edh:run-index-v1"
        if ref:
            errors = registry.validate(json.loads(path.read_text()), ref)
            assert not errors, (str(path.relative_to(root)), errors)
            checked += 1
    return checked


def test_the_records_match_the_published_schemas(bed):
    registry = schema_registry()
    bed.job()
    collect = bed.tmp / "c"
    body = (f'os.makedirs("{collect}", exist_ok=True)\nopen("{collect}/m.pt", "w").write("x")\n'
            'print("Learning iteration 3/10"); print("Mean reward: -1.5"); sys.exit(1)')
    assert bed.run(contract(collect=[str(collect)]), bed.workload(body), cli_env()).returncode == 1
    assert bed.run(contract(), bed.workload('print("ok")'), {"AWS_BATCH_JOB_ID": OTHER_JOB_ID}).returncode == 0
    assert bed.run(contract(), bed.workload("pass"), dict(eks_env(), PAI_EDH_JOB="isaac-lab-ppo-eks-1")).returncode == 0
    local = bed.tmp / "local-records"
    assert bed.run(contract(records=f"file://{local}", bucket=None), ["/nonexistent/x"],
                   {"PAI_BACKEND": "local", "PAI_RUN_ID": "isaac-lab-ppo-local-1"}).returncode == 127
    assert check_records(registry, bed.root / "s3" / RECORDS) == 9
    assert check_records(registry, local) == 3


# ----------------------------------------------------------------------------------------------- the shim

def render_shim(python: str, entrypoint=None) -> str:
    from pai.edh.cmd_catalog_admin import render_shim as render

    text = render((JOB_LAYER / "pai-run.sh").read_bytes(), python, entrypoint).decode()
    return text.replace("PAI_RUN_DIR=/usr/local/lib/pai", f"PAI_RUN_DIR='{JOB_LAYER}'")


def run_shim(tmp_path, text, args, env, shell="/bin/sh"):
    shim = tmp_path / "pai-run"
    shim.write_text(text)
    return subprocess.run([shell, str(shim), *args], env=env, capture_output=True, text=True, timeout=90)


def test_the_shim_without_a_contract_execs_the_original_entrypoint(tmp_path):
    entry = tmp_path / "ep.sh"
    entry.write_text('#!/bin/sh\necho "original $*"\n')
    entry.chmod(0o755)
    result = run_shim(tmp_path, render_shim("/nonexistent/python", [str(entry)]), ["batch-train"],
                      {"PATH": "/bin"})
    assert result.returncode == 0 and result.stdout == "original batch-train\n" and result.stderr == ""


def test_the_shim_with_a_broken_python_path_falls_back_and_still_runs(bed):
    bed.tool("python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    env = bed.env({"PAI_BACKEND": "local", "PAI_RUN_ID": "gpu-check-shim"})
    env["PAI_RUN_CONTRACT"] = json.dumps(contract(entry="gpu-check", records=f"file://{bed.tmp}/rec", bucket=None))
    result = run_shim(bed.tmp, render_shim("/nonexistent/python3"), bed.workload('print("workload ran")'), env)
    assert result.returncode == 0, result.stderr
    assert "workload ran" in result.stdout and "PAI_RUN gpu-check-shim" in result.stderr
    assert (bed.tmp / "rec/v1/runs/gpu-check/gpu-check-shim/status.json").is_file()


def test_the_shim_without_any_python_runs_the_workload_degraded(tmp_path):
    workload = tmp_path / "work.sh"
    workload.write_text("#!/bin/sh\necho no-python-needed\nexit 3\n")
    workload.chmod(0o755)
    text = render_shim("/nonexistent/python3").replace(" /usr/bin/python3; do", " /nonexistent/usr-python3; do")
    empty = tmp_path / "empty"
    empty.mkdir()
    env = {"PATH": str(empty), "PAI_RUN_CONTRACT": json.dumps(contract())}
    result = run_shim(tmp_path, text, [str(workload)], env)
    assert result.returncode == 3 and result.stdout == "no-python-needed\n"
    assert result.stderr.strip() == "PAI_RUN_DEGRADED no usable python"


def test_the_wrapper_runs_isolated_from_pythonpath(bed):
    evil = bed.tmp / "evil"
    evil.mkdir()
    (evil / "json.py").write_text("raise SystemExit('PYTHONPATH reached the wrapper')\n")
    bed.tool("python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    env = bed.env({"PAI_BACKEND": "local", "PAI_RUN_ID": "gpu-check-iso", "PYTHONPATH": str(evil),
                   "PYTHONHOME": str(evil)})
    env["PAI_RUN_CONTRACT"] = json.dumps(contract(entry="gpu-check", records=f"file://{bed.tmp}/rec", bucket=None))
    result = run_shim(bed.tmp, render_shim("python3"), ["/bin/sh", "-c", "echo isolated-ok"], env)
    assert result.returncode == 0, result.stderr
    assert "isolated-ok" in result.stdout and "reached the wrapper" not in result.stderr
    assert (bed.tmp / "rec/v1/runs/gpu-check/gpu-check-iso/run.json").is_file()


def test_the_shim_self_test_and_its_failure_without_python(bed, tmp_path):
    bed.tool("python3", f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
    result = run_shim(bed.tmp, render_shim("python3"), ["--self-test"], bed.env())
    assert result.stdout.startswith("PAI_RUN_SELFTEST python ok ")
    text = render_shim("/nonexistent/python3").replace(" /usr/bin/python3; do", " /nonexistent/usr-python3; do")
    empty = tmp_path / "empty"
    empty.mkdir()
    result = run_shim(tmp_path, text, ["--self-test"], {"PATH": str(empty)})
    assert result.returncode == 1 and "PAI_RUN_SELFTEST python fail" in result.stdout


@pytest.mark.skipif(shutil.which("dash") is None, reason="dash is not installed")
def test_the_shim_runs_under_dash(tmp_path):
    entry = tmp_path / "ep.sh"
    entry.write_text('#!/bin/sh\necho "dash $*"\n')
    entry.chmod(0o755)
    result = run_shim(tmp_path, render_shim("/nonexistent/python", [str(entry)]), ["a", "b c"], {"PATH": "/bin"},
                      shell=shutil.which("dash"))
    assert result.returncode == 0 and result.stdout == "dash a b c\n"


# ----------------------------------------------------------------------------------------------- the rules, in process

def test_the_run_id_rules():
    env = {"AWS_BATCH_JOB_ID": JOB_ID}
    assert pr.derive_run_id("isaac-lab-ppo", env, "batch") == ("isaac-lab-ppo-j000000001111", "AWS_BATCH_JOB_ID")
    assert pr.derive_run_id("x-y", {"PAI_RUN_ID": RUN_ID}, "batch") == (RUN_ID, "PAI_RUN_ID")
    assert pr.derive_run_id("x-y", {"PAI_EDH_JOB": "jdoe-01"}, "eks") == ("jdoe-01", "PAI_EDH_JOB")
    generated, how = pr.derive_run_id("gpu-check", {}, "local", now=0, rand=SimpleNamespace(randrange=lambda n: 10))
    assert (generated, how) == ("gpu-check-700101-000000-000a", "generated") and pr.RUN_ID_RE.match(generated)
    for bad in ({"PAI_RUN_ID": "Upper"}, {"PAI_RUN_ID": "a" * 52}, {"AWS_BATCH_JOB_ARRAY_INDEX": "3"}):
        with pytest.raises(pr.Refusal):
            pr.derive_run_id("x-y", bad, "batch")
    with pytest.raises(pr.Refusal):
        pr.derive_run_id("x-y", {"PAI_EDH_JOB": "has.dots"}, "eks")
    assert len(pr.derive_run_id("a" * 32, env, "batch")[0]) <= 51


def test_records_always_live_in_the_v1_folder():
    assert pr.parse_location("s3://pai-test-run-records/v1") == ("s3", "pai-test-run-records", "v1")
    assert pr.parse_location("s3://pai-test-run-records") == ("s3", "pai-test-run-records", "v1")
    assert pr.parse_location("s3://pai-test-run-records/team-a") == ("s3", "pai-test-run-records", "team-a/v1")
    assert pr.parse_location("file:///pai/run") == ("file", "/pai/run", "v1")
    assert pr.parse_location("file:///pai/run/v1/") == ("file", "/pai/run", "v1")
    for bad in ("{records.uri}", "file://relative", "file:///a/../b", "s3://Bad_Bucket/v1", "https://x/v1", None):
        assert pr.parse_location(bad) is None, bad
    rendered, prefix, uri = pr.render_outputs({"bucket": "{outputs.bucket}", "base": "edh-runs/e",
                                               "env": {"P": "{outputs.prefix}"}}, "r1")
    assert (rendered, uri) == ({}, None), "an unfilled deploy-time placeholder never becomes a bucket"


def test_the_budget_rules():
    doc = {"max_runtime_s": 28800, "default_runtime_s": 1800}
    explicit = {"PAI_EDH_TIMEOUT_SECONDS": "3600"}
    assert pr.budget_seconds(doc, explicit, "batch", 7200) == (3600, "PAI_EDH_TIMEOUT_SECONDS")
    assert pr.budget_seconds(doc, {"PAI_EDH_TIMEOUT_SECONDS": "3600"}, "batch", 600) == (600, "execution-timeout")
    assert pr.budget_seconds(doc, {"PAI_EDH_TIMEOUT_SECONDS": "99999"}, "eks") == (28800, "max-runtime")
    assert pr.budget_seconds(doc, {}, "batch", 14400) == (14400, "execution-timeout"), "a typed timeout is honoured"
    assert pr.budget_seconds(doc, {}, "batch", 86400) == (1800, "default-runtime"), "86400 counts as empty"
    assert pr.budget_seconds(doc, {}, "batch", None) == (1800, "default-runtime"), "DescribeJobs denied"
    assert pr.budget_seconds(doc, {}, "eks") == (1800, "default-runtime")
    assert pr.budget_seconds({"max_runtime_s": 600}, {}, "batch", 14400) == (600, "max-runtime")
    assert pr.budget_seconds({}, {}, "local") == (None, "none")
    assert pr.budget_seconds(doc, {"PAI_EDH_TIMEOUT_SECONDS": "abc"}, "eks") == (1800, "default-runtime")


def test_the_upload_grace():
    assert pr.upload_grace({}, 1800) == 180 and pr.upload_grace({}, 28800) == 600 and pr.upload_grace({}, 600) == 120
    assert pr.upload_grace({}, 100) == 50, "never more than half the budget"
    assert pr.upload_grace({"upload_grace_seconds": 300}, 1800) == 300


def test_the_eks_deadline_uses_the_submit_time_and_the_first_pod():
    start, first, submitted = 10_000.0, 9_000.0, 8_000.0
    assert pr.hard_deadline_wall("batch", 600, start) == 10_600.0
    assert pr.hard_deadline_wall("eks", 600, start, first) == 9_600.0, "a replacement pod counts from the first"
    assert pr.hard_deadline_wall("eks", 600, start, None, submitted, 900) == 9_500.0, "submit + T + allowance"
    assert pr.hard_deadline_wall("eks", 600, start, None, None, 900) == 10_600.0, "portal runs: this pod's start"
    assert pr.hard_deadline_wall("eks", None, start) is None
    assert pr.parse_iso("2026-12-18T09:12:05Z") == pr.parse_iso("2026-12-18T09:12:05.250+00:00")
    assert pr.parse_iso("yesterday") is None


def test_the_reaper_never_touches_tracked_processes():
    waited = []
    reaper = pr.Reaper(True, scanner=lambda: [11, 12, 13], waiter=waited.append)
    reaper.tracked.update({12})
    assert reaper.reap() == 2 and waited == [11, 13]
    off = pr.Reaper(False, scanner=lambda: [11], waiter=waited.append)
    assert off.reap() == 0 and waited == [11, 13]
    child = reaper.spawn([sys.executable, "-I", "-c", "pass"])
    assert child.pid in reaper.tracked
    child.wait()
    reaper.release(child.pid)
    assert child.pid not in reaper.tracked


def test_the_signal_handlers_never_take_a_lock(monkeypatch):
    """A handler runs in the main thread between two bytecodes; if it waited for a lock that the main thread holds
    (threading.Event.set does), the wrapper would hang forever. The handlers only set attributes, write one byte to
    a pipe and call kill()."""
    import threading

    run = pr.Run(contract(), {"PAI_BACKEND": "local"}, [], {})

    def refuse(*args, **kwargs):
        raise AssertionError("a signal handler took a lock")

    monkeypatch.setattr(threading.Condition, "__enter__", refuse)
    monkeypatch.setattr(threading.Condition, "notify_all", refuse)
    run.child = SimpleNamespace(pid=2 ** 22 + 12345, returncode=None)   # no such process: kill() just fails
    run.on_signal(signal.SIGTERM, None)
    run.on_child_signal(signal.SIGCHLD, None)
    monkeypatch.undo()
    assert run.signal == signal.SIGTERM and run.stop_uploads.is_set()
    started = time.monotonic()
    run.wake.wait(5.0)
    assert time.monotonic() - started < 1.0, "the handlers woke the loop"


def test_zombie_children_reads_proc(tmp_path):
    for pid, stat in ((5, "5 (sh) Z 1 5 5"), (6, "6 (a b) c) Z 1 6 6"), (7, "7 (py) S 1 7 7"), (8, "8 (x) Z 2 8 8")):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(stat)
    (tmp_path / "self").mkdir()
    assert sorted(pr.zombie_children(1, str(tmp_path))) == [5, 6]
    assert pr.zombie_children(1, str(tmp_path / "missing")) == []


class FakeS3Client:
    """Shaped like a boto3 S3 client, with botocore-like errors."""

    class Error(Exception):
        def __init__(self, code, status):
            super().__init__(f"An error occurred ({code})")
            self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}

    def __init__(self, members=("Bucket", "Key", "Body", "IfNoneMatch")):
        self.objects, self.calls = {}, []
        operation = SimpleNamespace(input_shape=SimpleNamespace(members=dict.fromkeys(members)))
        self.meta = SimpleNamespace(service_model=SimpleNamespace(operation_model=lambda name: operation))

    def put_object(self, **kwargs):
        self.calls.append(kwargs)
        key = (kwargs["Bucket"], kwargs["Key"])
        if kwargs.get("IfNoneMatch") == "*" and key in self.objects:
            raise self.Error("PreconditionFailed", 412)
        self.objects[key] = kwargs["Body"]


def test_the_boto3_client_path():
    client = FakeS3Client()
    module = SimpleNamespace(__version__="1.35.40", client=lambda name, config=None: client)
    store = pr.Boto3Store(module)
    assert store.conditional_supported() and store.version == "1.35.40"
    store.put_bytes("b", "k", b"1", if_none_match=True)
    with pytest.raises(pr.StoreError) as raised:
        store.put_bytes("b", "k", b"2", if_none_match=True)
    assert raised.value.precondition and client.objects[("b", "k")] == b"1"
    assert client.calls[0]["IfNoneMatch"] == "*"
    old = pr.Boto3Store(SimpleNamespace(client=lambda name, config=None: FakeS3Client(("Bucket", "Key"))))
    assert not old.conditional_supported(), "an older boto3 means degraded mode, never an unconditional write"
    denied = pr.Boto3Store._error(FakeS3Client.Error("AccessDenied", 403))
    assert denied.denied and pr.Boto3Store._error(FakeS3Client.Error("ConditionalRequestConflict", 409)).conflict


def test_the_aws_cli_errors_are_classified():
    error = pr.AwsCliStore._error("\nAn error occurred (PreconditionFailed) when calling the PutObject operation", 254)
    assert error.precondition
    assert pr.AwsCliStore._error("aws: error: Unknown options: --if-none-match, *", 252).code == "Unsupported"
    assert pr.AwsCliStore._error("Unable to locate credentials. You can configure ...", 253).denied
    assert pr.AwsCliStore._error("An error occurred (409) when calling the PutObject operation", 254).conflict


def test_metrics_from_a_file_and_from_json_lines(tmp_path):
    (tmp_path / "training_metadata.json").write_text(json.dumps({"embodiment_config": "g1_dex3", "max_steps": 15}))
    observer = pr.Observer({"metrics": {"file": "training_metadata.json", "format": "json",
                                        "result": "embodiment {embodiment_config}, {max_steps} steps"}})
    metrics, result = observer.results(str(tmp_path))
    assert result == "embodiment g1_dex3, 15 steps" and metrics["max_steps"] == 15
    lines = pr.Observer({"metrics": {"log_pattern": r"^G1VEL_RUN (?P<json>\{.*\})$", "format": "json-lines",
                                     "result": "{run}: success {success_rate}"}})
    for run in ("flat", "rough"):
        lines.feed('G1VEL_RUN {"run": "%s", "success_rate": 0.9}' % run)
    metrics, result = lines.results(None)
    assert result == "flat: success 0.9; rough: success 0.9"
    assert metrics == {"flat.success_rate": 0.9, "rough.success_rate": 0.9}, "scalars only, as the status schema"
    escaped = pr.Observer({"metrics": {"file": "../etc/passwd", "format": "json", "result": "{root}"}})
    assert escaped.results(str(tmp_path)) == ({}, None)


def test_templates_never_evaluate_attributes():
    assert pr.render_template("{a}-{b}", {"a": 1, "b": "x"}) == "1-x"
    assert pr.render_template("{a}", {}) is None
    assert pr.render_template("{0.__class__}", {"0": 1}) == "{0.__class__}"
    rendered, prefix, uri = pr.render_outputs({"bucket": "b-b", "base": "edh-runs/e",
                                               "env": {"P": "{outputs.prefix}", "U": "{outputs.uri}/r",
                                                       "X": "{unknown.name}", "bad name": "{run.id}"}}, "r1")
    assert rendered == {"P": "edh-runs/e/r1", "U": "s3://b-b/edh-runs/e/r1/r", "X": "{unknown.name}"}
    assert (prefix, uri) == ("edh-runs/e/r1", "s3://b-b/edh-runs/e/r1")
    assert pr.render_outputs({"base": "edh-runs/e", "env": {"P": "{outputs.prefix}"}}, "r1") == ({}, "edh-runs/e/r1",
                                                                                                  None)


def test_the_log_cap_keeps_one_rotating_part(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "LOG_CAP_BYTES", 100)
    monkeypatch.setattr(pr, "PART_BYTES", 64)
    run = pr.Run(contract(entry="gpu-check", records=f"file://{tmp_path}", bucket=None),
                 {"PAI_BACKEND": "local", "PAI_RUN_ID": "gpu-check-cap"}, [], {})
    run.records, run.records_ok, run.run_id, run.entry = (pr.FileStore(str(tmp_path)), "", ""), True, \
        "gpu-check-cap", "gpu-check"
    for chunk in (b"a" * 60, b"b" * 60, b"c" * 60, b"d" * 60):
        run._append_log(chunk)
        run.flush_logs()
    parts = sorted((tmp_path / "logs/gpu-check/gpu-check-cap").glob("part-*.log"))
    assert [p.name for p in parts] == ["part-1-00001.log", "part-1-00002.log"]
    assert parts[0].read_bytes() == b"a" * 60 and parts[1].read_bytes() == (b"c" * 60 + b"d" * 60)[-64:]
    assert run.log_rotating is not None


def test_the_wrapper_stays_python38_compatible():
    import ast
    import re

    source = WRAPPER.read_text()
    ast.parse(source, feature_version=(3, 8))
    newer = re.compile(r"\.removeprefix\(|\.removesuffix\(|\bzoneinfo\b|functools\.cache\b|waitstatus_to_exitcode"
                       r"|\bprocess_group=|\bpairwise\b|math\.lcm|\.is_relative_to\(")
    assert not [line for line in source.splitlines() if newer.search(line)]
    assert "from __future__ import annotations" in source, "annotations are never evaluated on 3.8"


@pytest.mark.skipif(not Path("/usr/bin/python3").is_file(), reason="no system Python")
def test_the_wrapper_runs_on_an_older_system_python(bed):
    version = subprocess.run(["/usr/bin/python3", "-I", "-c", "import sys; print(sys.version_info[:2] >= (3, 8))"],
                             capture_output=True, text=True, timeout=60).stdout.strip()
    if version != "True":
        pytest.skip("the system Python is older than 3.8")
    result = bed.run(contract(entry="gpu-check", records=f"file://{bed.tmp}/rec", bucket=None),
                     ["/bin/sh", "-c", "echo system-python; exit 4"], {"PAI_BACKEND": "local", "PAI_RUN_ID": "g-1"},
                     flags=("-I",), python="/usr/bin/python3")
    assert result.returncode == 4 and "system-python" in result.stdout
    assert json.loads((bed.tmp / "rec/v1/runs/gpu-check/g-1/status.json").read_text())["state"] == "failed"
