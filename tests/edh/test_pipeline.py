"""Tests for ``pai edh pipeline`` (pai/edh/cmd_pipeline.py): chains of catalog runs.

Everything runs offline. The real ``EdhClient`` talks to a stateful fake EDH Batch front door (definitions, queues,
the caller's own job listing, submit and terminate; dependants of a failed job fail the way AWS Batch fails them),
time is a fake clock, and steps on this machine use a fake container runtime. The tests cover:

* the planner: cycles, unknown entries, kinds, ``require`` attributes, at most 20 parents, typed parameters, strict
  pipeline files;
* ``batch-dependencies``: every step submitted at once in topological order, each with ``job_dependencies`` on its
  parents, the consumer bound to the producer's deterministic prefix;
* ``driver`` mode with a step on this machine, with and without ``--watch``;
* ``resume``: only failed and unstarted steps, new run ids for steps that ran, dependants re-rendered against the new
  producer run, and idempotence through the name lookup;
* ``cancel``: only jobs in the caller's own listing, after a confirmation;
* exit codes 0, 10 (with ``error.step``), 130 (nothing cancelled), and the refusals (2, 4, 5, 8);
* owner-only records without any token.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import subprocess
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from pai.edh import cmd_batch
from pai.edh import cmd_pipeline as cp
from pai.edh import local_run as lr
from pai.edh import pricing
from pai.edh.client import EdhClient, EdhTransportError
from pai.edh.config import EdhSettings
from pai.edh.credentials import TokenStore, state_dir

ACCOUNT = "111122223333"
REGION = "eu-west-1"
HOST = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
TOKEN = "edh_" + "P" * 48
USER = "jdoe"
CLUSTER = "edh-test1"
API = "/api/containers/batch"
START = datetime(2026, 12, 18, 9, 12, 5, tzinfo=timezone.utc)
OUTPUTS_BUCKET = f"pai-dev-checkpoints-{ACCOUNT}"
DATASETS = f"pai-dev-datasets-{ACCOUNT}"
IMAGE_ISAAC = f"{HOST}/physical-ai/isaac-lab@sha256:{'a1' * 32}"
IMAGE_ARENA = f"{HOST}/physical-ai/isaac-lab@sha256:{'d4' * 32}"
IMAGE_GROOT = f"{HOST}/physical-ai/gr00t-training@sha256:{'b2' * 32}"


def _digest(name: str) -> str:
    return "sha256:" + hashlib.sha256(name.encode()).hexdigest()


# ----------------------------------------------------------------------------------------------- the catalog lock

ISAAC_LAB_PPO = {
    "title": "Isaac Lab PPO, 1 GPU", "category": "training",
    "image": {"key": "isaac-lab", "contract": "v1"},
    "entrypoint": {"cmd": ["batch-train"]},
    "resources": {"gpus": 1, "vcpus": 16, "memory_mib": 60000, "shm_mib": 16384},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab", "retry_on_host_failure": True},
                 "eks": {"pool": "gpu", "cpu": 14, "memory_gib": 100},
                 "local": {"supported": True, "min_gpu_memory_gib": 24, "collect": ["/tmp/checkpoints"]}},
    "settings": {
        "framework": {"env": "FRAMEWORK", "type": "enum", "choices": ["rsl_rl", "skrl", "rl_games"], "default": "rsl_rl"},
        "max_iterations": {"env": "MAX_ITERATIONS", "type": "integer", "min": 1, "max": 100000, "default": 1500},
        "num_envs": {"env": "NUM_ENVS", "type": "integer", "min": 1, "max": 65536, "default": 4096},
        "task": {"env": "TASK", "type": "string", "pattern": "^Isaac-[A-Za-z0-9-]+-v[0-9]+$", "max_length": 120,
                 "default": "Isaac-Velocity-Flat-G1-v0"},
    },
    "constants": {"AWS_REGION": "{aws.region}"},
    "presets": {"full": {"max_runtime": "4h", "expected": {"duration": "30m", "source": "documented"}},
                "smoke": {"settings": {"max_iterations": 10, "num_envs": 256}, "max_runtime": "30m",
                          "expected": {"duration": "8m", "source": "inferred"}}},
    "default_preset": "smoke",
    "limits": {"max_runtime": "8h", "startup_allowance": "15m"},
    "outputs": {"env": {"CHECKPOINT_BUCKET": "{outputs.bucket}", "CHECKPOINT_PREFIX": "{outputs.prefix}"}},
    "produces": [{"kind": "rl-checkpoint", "attributes": {"framework": "{settings.framework}", "task": "{settings.task}"}}],
}

ARENA_VELOCITY = {
    "title": "Arena G1 velocity evaluation", "category": "evaluation",
    "image": {"key": "arena-g1-velocity", "contract": "v1", "requires_contract": True},
    "entrypoint": {"cmd": []},
    "resources": {"gpus": 1, "vcpus": 16, "memory_mib": 122880, "shm_mib": 16384},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab", "retry_on_host_failure": True},
                 "local": {"supported": False}},
    "settings": {"num_episodes": {"env": "NUM_EPISODES", "type": "integer", "min": 1, "max": 1000, "default": 16}},
    "inputs": {"checkpoint": {"kinds": ["rl-checkpoint"], "format": "bucket-prefix", "env_bucket": "DATA_BUCKET",
                              "env_prefix": "CHECKPOINT_PREFIX", "required": True, "flag": "--checkpoint",
                              "require": [{"attribute": "framework", "equals": "rsl_rl"},
                                          {"attribute": "task", "matches": "^Isaac-Velocity-(Flat|Rough)-G1-v[0-9]+$",
                                           "severity": "warning"}]}},
    "rules": [{"rule": "same-bucket", "input": "checkpoint", "message": "The checkpoint must be in the outputs bucket."}],
    "presets": {"eval": {"max_runtime": "1h", "expected": {"duration": "10m", "source": "inferred"}}},
    "default_preset": "eval",
    "limits": {"max_runtime": "2h", "startup_allowance": "20m"},
    "outputs": {"env": {"RESULTS_PREFIX": "{outputs.prefix}/results"}},
    "produces": [{"kind": "arena-results"}],
}

PPO_REPLAY = {   # a team entry that reads an Isaac Lab checkpoint, also from a local folder
    "title": "Replay an Isaac Lab policy", "category": "evaluation",
    "image": {"key": "isaac-lab", "contract": "v1"},
    "entrypoint": {"cmd": ["replay"]},
    "resources": {"gpus": 1, "vcpus": 4, "memory_mib": 16384, "shm_mib": 1024},
    "backends": {"preferred": ["batch"], "batch": {"component": "isaac-lab"},
                 "local": {"supported": True, "collect": ["/tmp/replay"]}},
    "inputs": {"checkpoint": {"kinds": ["rl-checkpoint"], "format": "s3-prefix", "env": "CHECKPOINT_S3_URI",
                              "required": True, "flag": "--checkpoint",
                              "require": [{"attribute": "framework", "equals": "rsl_rl"}],
                              "local": {"mount": "/opt/ml/checkpoint", "env": "CHECKPOINT_DIR",
                                        "unset": ["CHECKPOINT_S3_URI"]}}},
    "presets": {"default": {"max_runtime": "30m", "expected": {"duration": "5m", "source": "inferred"}}},
    "default_preset": "default",
    "limits": {"max_runtime": "1h", "startup_allowance": "10m"},
    "produces": [{"kind": "video"}],
}

GR00T_N17 = {
    "title": "GR00T N1.7 fine-tune, 1 GPU", "category": "training",
    "image": {"key": "gr00t-training-n17", "contract": "v1"},
    "entrypoint": {"cmd": ["batch-train"]},
    "resources": {"gpus": 1, "vcpus": 16, "memory_mib": 122880, "shm_mib": 16384},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "gr00t"}},
    "settings": {"embodiment": {"env": "EMBODIMENT_CONFIG", "type": "enum", "choices": ["g1_dex3", "ur3"],
                                "default": "g1_dex3"},
                 "max_steps": {"env": "MAX_STEPS", "type": "integer", "min": 1, "max": 200000, "default": 5000}},
    "inputs": {"dataset": {"kinds": ["lerobot-dataset"], "format": "s3-prefix", "env": "DATASET_S3_URI",
                           "scopes": ["datasets"], "required": True, "flag": "--dataset"}},
    "presets": {"full": {"settings": {"max_steps": 5000}, "max_runtime": "14h",
                         "expected": {"duration": "12h", "source": "inferred"}},
                "smoke": {"settings": {"max_steps": 15}, "max_runtime": "1h",
                          "expected": {"duration": "8m", "source": "documented"}}},
    "default_preset": "smoke",
    "limits": {"max_runtime": "24h", "startup_allowance": "30m"},
    "outputs": {"env": {"CHECKPOINT_BUCKET": "{outputs.bucket}", "CHECKPOINT_PREFIX": "{outputs.prefix}"}},
    "produces": [{"kind": "gr00t-checkpoint", "attributes": {"model": "n17", "embodiment": "{settings.embodiment}"}}],
}

ARENA_DEX3 = {
    "title": "Arena G1 Dex3 evaluation of a GR00T checkpoint", "category": "evaluation",
    "image": {"key": "arena-g1-dex3", "contract": "v1"},
    "entrypoint": {"cmd": []},
    "resources": {"gpus": 1, "vcpus": 16, "memory_mib": 122880, "shm_mib": 16384},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab"}},
    "settings": {"mode": {"env": "MODE", "type": "enum", "choices": ["eval", "gate0", "record"], "default": "eval"}},
    "inputs": {"checkpoint": {"kinds": ["gr00t-checkpoint"], "format": "s3-prefix", "env": "CHECKPOINT_S3_URI",
                              "required": True, "flag": "--checkpoint",
                              "require": [{"attribute": "embodiment", "equals": "g1_dex3"},
                                          {"attribute": "model", "equals": "n17"}]},
               "start_pose": {"format": "s3-uri", "env": "START_POSE_S3_URI", "scopes": ["datasets"], "required": True,
                              "flag": "--start-pose",
                              "derive": "{producer.checkpoint.inputs.dataset}data/chunk-000/episode_000000.parquet"}},
    "presets": {"gate0": {"settings": {"mode": "gate0"}, "max_runtime": "30m",
                          "expected": {"duration": "15m", "source": "inferred"}}},
    "default_preset": "gate0",
    "limits": {"max_runtime": "3h", "startup_allowance": "25m"},
    "outputs": {"env": {"RESULTS_S3_URI": "{outputs.uri}/results"}},
    "produces": [{"kind": "eval-report"}],
}

G1_PIPELINE = {"apiVersion": cp.API_VERSION, "kind": "Pipeline", "id": "g1-velocity-train-eval", "version": 1,
               "title": "Train a G1 velocity policy, then score it in Arena",
               "params": {"iterations": {"type": "integer", "min": 1, "max": 100000, "default": 1500}},
               "steps": {"train": {"entry": "isaac-lab-ppo", "preset": "full",
                                   "set": {"max_iterations": "{params.iterations}", "task": "Isaac-Velocity-Flat-G1-v0",
                                           "framework": "rsl_rl"}},
                         "eval": {"entry": "arena-g1-velocity-eval", "after": ["train"],
                                  "inputs": {"checkpoint": "{steps.train.outputs}"}}}}

GR00T_PIPELINE = {"apiVersion": cp.API_VERSION, "kind": "Pipeline", "id": "gr00t-n17-g1-train-eval", "version": 1,
                  "title": "Fine-tune GR00T N1.7 on G1 Dex3 data, then gate it in Arena",
                  "params": {"dataset": {"type": "s3-prefix", "required": True},
                             "steps": {"type": "integer", "min": 1, "max": 200000, "default": 5000}},
                  "steps": {"train": {"entry": "gr00t-n17-finetune", "preset": "full",
                                      "set": {"embodiment": "g1_dex3", "max_steps": "{params.steps}"},
                                      "inputs": {"dataset": "{params.dataset}"}},
                            "gate": {"entry": "arena-g1-dex3-eval", "preset": "gate0", "after": ["train"],
                                     "inputs": {"checkpoint": "{steps.train.outputs}"}}}}


def make_lock() -> dict:
    entries = {}
    for eid, compiled in (("isaac-lab-ppo", ISAAC_LAB_PPO), ("arena-g1-velocity-eval", ARENA_VELOCITY),
                          ("ppo-replay", PPO_REPLAY), ("gr00t-n17-finetune", GR00T_N17),
                          ("arena-g1-dex3-eval", ARENA_DEX3)):
        entries[eid] = {"version": 1, "digest": _digest(eid), "origin": "builtin",
                        "docs": {"title": compiled["title"], "maturity": "preview"},
                        "compiled": dict(copy.deepcopy(compiled), id=eid, version=1)}
    pipelines = {}
    for doc in (G1_PIPELINE, GR00T_PIPELINE):
        pipelines[doc["id"]] = compiled_pipeline(doc)
    return {"schema": lr.LOCK_SCHEMA, "min_cli_version": "0.1.0", "catalog_digest": _digest("catalog"),
            "images": {"isaac-lab": {"repository": "{project}/isaac-lab", "tag": "3.0.0-beta2-g1"}},
            "entries": entries, "pipelines": pipelines}


def compiled_pipeline(doc: dict) -> dict:
    """A pipeline as the compiler writes it into the lock: canonical (sorted) keys with the source order in
    ``order``, the title in ``docs``, and the defaults filled in."""
    steps = {}
    for name, step in doc["steps"].items():
        steps[name] = {"after": step.get("after", []), "backend": step.get("backend", "auto"), "entry": step["entry"],
                       "inputs": step.get("inputs", {}), "preset": step.get("preset"), "set": step.get("set", {})}
    compiled = {"id": doc["id"], "order": {"params": list(doc.get("params") or {}), "steps": list(doc["steps"])},
                "params": {k: dict(v, required=bool(v.get("required"))) for k, v in sorted((doc.get("params") or
                                                                                             {}).items())},
                "steps": dict(sorted(steps.items())), "version": doc["version"]}
    return {"compiled": compiled, "digest": _digest(doc["id"]), "docs": {"title": doc["title"]},
            "enabled_by_default": True, "origin": "builtin", "version": doc["version"]}


def contract(entry_id: str) -> str:
    return json.dumps({"v": 1, "entry": entry_id, "records": f"s3://pai-dev-run-records-{ACCOUNT}/v1",
                       "outputs": {"bucket": OUTPUTS_BUCKET, "base": f"edh-runs/{entry_id}", "env": {}},
                       "entrypoint": None, "max_runtime_s": 28800, "default_runtime_s": 1800, "startup_s": 900},
                       separators=(",", ":"))


def definition(entry_id: str, *, image=IMAGE_ISAAC, queue="pai-dev-isaac-lab", revision=3, run_contract=True,
               env=()) -> dict:
    environment = [{"name": n, "value": v} for n, v in env]
    environment += [{"name": "PAI_CATALOG", "value": f"v1/1/{_digest(entry_id)[7:19]}"},
                    {"name": "AWS_REGION", "value": REGION}]
    if run_contract:
        environment.append({"name": "PAI_RUN_CONTRACT", "value": contract(entry_id)})
    return {"jobDefinitionName": f"pai-dev-{entry_id}", "revision": revision, "status": "ACTIVE", "type": "container",
            "jobDefinitionArn": f"arn:aws:batch:{REGION}:{ACCOUNT}:job-definition/pai-dev-{entry_id}:{revision}",
            "containerProperties": {"image": image, "command": [], "environment": environment},
            "timeout": {"attemptDurationSeconds": 1800}, "retryStrategy": {"attempts": 2},
            "platformCapabilities": ["EC2"],
            "tags": {"pai:workload": entry_id, "pai:protected": "true", "pai:queue": queue,
                     "pai:instance-type": "g6e.4xlarge", f"edh:visibility:{CLUSTER}": "true"}}


def queue(name: str) -> dict:
    return {"jobQueueName": name, "jobQueueArn": f"arn:aws:batch:{REGION}:{ACCOUNT}:job-queue/{name}",
            "state": "ENABLED", "status": "VALID", "priority": 1, "jobQueueType": "ECS",
            "computeEnvironmentOrder": [{"order": 1, "computeEnvironment": "ce"}],
            "tags": {"pai:protected": "true", f"edh:visibility:{CLUSTER}": "true"}}


def default_definitions() -> list:
    return [definition("isaac-lab-ppo"), definition("arena-g1-velocity-eval", image=IMAGE_ARENA),
            definition("ppo-replay"), definition("gr00t-n17-finetune", image=IMAGE_GROOT, queue="pai-dev-gr00t"),
            definition("arena-g1-dex3-eval", image=IMAGE_ARENA)]


# ----------------------------------------------------------------------------------------------- fakes

class Clock:
    """Fake time: ``sleep`` advances it and runs the test's script (job state changes)."""

    def __init__(self):
        self.now = START
        self.sleeps: list = []
        self.script = None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)
        if self.script is not None:
            self.script(self)


class FakeEdh:
    """EDH's Batch front door with AWS Batch's dependency behaviour; records every request."""

    def __init__(self, clock: Clock, definitions=None, queues=None):
        self.clock = clock
        self.definitions = default_definitions() if definitions is None else definitions
        self.queues = [queue("pai-dev-isaac-lab"), queue("pai-dev-gr00t")] if queues is None else queues
        self.jobs: list = []
        self.calls: list = []
        self.post_modes: list = []       # "ok" (default), "lost", "lost-hidden" or (status, body)
        self.hidden: set = set()         # job ids of a DISABLED queue: missing from the default listing only
        self.lagging: set = set()        # job ids not listed at all yet (listing lag)
        self.listing_errors = 0          # the next listings answer HTTP 500

    # -- helpers for the tests
    def job(self, name_or_step: str) -> dict:
        found = [j for j in self.jobs if j["jobName"] == name_or_step or j["jobName"].startswith(name_or_step)]
        assert found, name_or_step
        return found[-1]

    def set(self, job: dict, status: str, exit_code=None, reason=None) -> None:
        job["status"] = status
        if exit_code is not None:
            job["container"]["exitCode"] = exit_code
        if reason is not None:
            job["statusReason"] = reason
        if status == "FAILED":
            for other in self.jobs:
                if job["jobId"] in [d["jobId"] for d in other["dependsOn"]] and other["status"] in ("PENDING",
                                                                                                  "SUBMITTED"):
                    self.set(other, "FAILED", reason="Dependent Job failed")
        if status == "SUCCEEDED":
            for other in self.jobs:
                deps = [d["jobId"] for d in other["dependsOn"]]
                if job["jobId"] in deps and all(self.by_id(d)["status"] == "SUCCEEDED" for d in deps):
                    other["status"] = "RUNNABLE"

    def by_id(self, job_id: str) -> dict:
        return next(j for j in self.jobs if j["jobId"] == job_id)

    def posts(self) -> list:
        return [c for c in self.calls if c["method"] == "POST"]

    def deletes(self) -> list:
        return [c for c in self.calls if c["method"] == "DELETE"]

    def listings(self) -> list:
        return [c for c in self.calls if c["method"] == "GET" and c["path"] == f"{API}/jobs"]

    # -- the transport
    def send(self, method, target, headers, body, timeout, max_bytes=None):
        parts = urllib.parse.urlsplit(target)
        form = dict(urllib.parse.parse_qsl(body.decode())) if body else {}
        call = {"method": method, "path": parts.path, "params": dict(urllib.parse.parse_qsl(parts.query)),
                "form": form, "time": self.clock.now, "user": headers.get("X-EDH-USER")}
        self.calls.append(call)

        def ok(message):
            return 200, {"Content-Type": "application/json"}, json.dumps({"success": True, "message": message}).encode()

        if method == "GET" and parts.path == f"{API}/job_definition":
            return ok(self.definitions)
        if method == "GET" and parts.path == f"{API}/job_queue":
            return ok(self.queues)
        if method == "GET" and parts.path == f"{API}/jobs":
            named = call["params"].get("job_queue")          # a named queue is listed even when it is DISABLED
            if self.listing_errors:
                self.listing_errors -= 1
                return 500, {"Content-Type": "application/json"}, json.dumps(
                    {"success": False, "message": "Unable to describe job queues: throttled"}).encode()
            return ok([j for j in reversed(self.jobs) if (j["jobId"] not in self.hidden or named)
                       and j["jobId"] not in self.lagging and (not named or j["jobQueueName"] == named)
                       and j["tags"]["edh:JobOwner"] == call["user"]])
        if method == "POST" and parts.path == f"{API}/job":
            mode = self.post_modes.pop(0) if self.post_modes else "ok"
            if isinstance(mode, tuple):
                return mode[0], {"Content-Type": "application/json"}, json.dumps(mode[1]).encode()
            job = self._create(form, call["user"])
            if mode == "lost-hidden":
                self.lagging.add(job["jobId"])
            if mode in ("lost", "lost-hidden"):
                raise EdhTransportError(None, "connection reset by peer")
            return ok(f"Job {job['jobName']} submitted successfully. Job ID: {job['jobId']}")
        if method == "DELETE" and parts.path == f"{API}/job":
            job = self.by_id(form["job_id"])
            if job["tags"]["edh:JobOwner"] != call["user"]:
                return 500, {"Content-Type": "application/json"}, json.dumps(
                    {"success": False, "message": "This job does not seem to belong to you."}).encode()
            self.set(job, "FAILED", reason=form.get("reason") or "Terminated by user")
            return ok(f"Job {job['jobId']} terminated successfully.")
        return 404, {"Content-Type": "text/plain"}, b"Not Found"

    def _create(self, form: dict, user: str, owner: str | None = None) -> dict:
        job_id = f"6f1c2a3b-0000-4000-8000-{len(self.jobs) + 1:012d}"
        deps = [d for d in (form.get("job_dependencies") or "").split(",") if d]
        job = {"jobId": job_id, "jobName": form["job_name"], "jobQueue": form["job_queue"],
               "jobQueueName": form["job_queue"], "jobDefinition": form["job_definition"],
               "status": "PENDING" if deps else "RUNNABLE", "statusReason": None,
               "createdAt": int(self.clock.now.timestamp() * 1000), "dependsOn": [{"jobId": d} for d in deps],
               "container": {"environment": json.loads(form.get("envVars") or "[]"), "exitCode": None},
               "tags": {"edh:JobOwner": owner or user, "edh:ClusterId": CLUSTER}}
        self.jobs.append(job)
        return job

    def foreign_job(self, name: str) -> dict:
        """A job of another user (EDH never lists it to the caller)."""
        return self._create({"job_name": name, "job_queue": "pai-dev-isaac-lab", "job_definition": "x"}, "other",
                            owner="mallory")


class FakeSession:
    def __init__(self, method="iam-role"):
        self.method = method

    def get_credentials(self):
        return SimpleNamespace(method=self.method) if self.method else None

    def client(self, name, region_name=None):
        raise AssertionError(f"no AWS client expected here ({name})")


class FakeHost:
    """A GPU machine with rootless Podman for the steps on this machine."""

    def __init__(self, tmp_path: Path, exit_code=0):
        self.home = tmp_path / "home"
        self.home.mkdir(exist_ok=True)
        self.calls: list = []
        self.popen_calls: list = []
        self.exit_code = exit_code

    def which(self, name, path=None):
        return f"/usr/bin/{name}" if name in ("podman", "nvidia-smi", "nvidia-ctk") else None

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        tool, rest = os.path.basename(argv[0]), list(argv[1:])
        if tool == "nvidia-smi" and rest == ["-L"]:
            return subprocess.CompletedProcess(argv, 0, "GPU 0: NVIDIA L40S (UUID: GPU-0)\n", "")
        if tool == "nvidia-smi":
            return subprocess.CompletedProcess(argv, 0, "46068\n", "")
        if tool == "nvidia-ctk":
            return subprocess.CompletedProcess(argv, 0, "nvidia.com/gpu=all\nnvidia.com/gpu=0\n", "")
        if tool == "podman" and rest[:2] == ["image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 1, "", "unexpected")

    def popen(self, argv, env=None, **kwargs):
        host = self
        host.popen_calls.append({"argv": list(argv), "env": dict(env or {})})

        class Proc:
            stdout = iter(["local step output\n"])
            returncode = None

            def wait(self, timeout=None):
                self.returncode = host.exit_code
                return host.exit_code

        return Proc()


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch, *, definitions=None, user: str = USER, runs=None):
        self.tmp_path = tmp_path
        self.clock = Clock()
        self.edh = FakeEdh(self.clock, definitions)
        self.settings = EdhSettings(cluster_id=CLUSTER, endpoint="https://edh.example.com", user=user, region=REGION)
        if runs is not None:
            self.settings.runs = runs
        store = TokenStore(self.settings, layers=("env",), environ={"PAI_EDH_TOKEN": TOKEN, "PAI_EDH_USER": user})
        self.client = EdhClient(self.settings, store=store, transport=self.edh, sleep=lambda _s: None)
        self.host = FakeHost(tmp_path)
        self.lock = make_lock()
        self.session = FakeSession()
        monkeypatch.setattr(pricing, "quote", lambda instance_type, region, settings, **kw: pricing.PriceQuote(
            3.00424, pricing.SOURCE_PRICE_LIST, instance_type, region))
        monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: None)   # no AWS credentials

    def obj(self, **extra) -> dict:
        values = {"settings": self.settings, "client": self.client, "lock": self.lock, "clock": self.clock,
                  "sleep": self.clock.sleep, "tty": False, "environ": {"PATH": "/usr/bin", "HOME": str(self.host.home),
                                                                         "PAI_EDH_TOKEN": TOKEN},
                  "which": self.host.which, "runner": self.host.run, "popen": self.host.popen,
                  "cdi_dirs": [str(self.tmp_path / "no-cdi")], "aws_session": self.session, "uid": 1000,
                  "disk_free": lambda path: 500 * 2**30, "getrlimit": lambda name: (-1, -1),
                  "home": str(self.host.home)}
        values.update(extra)
        return values

    def run(self, *args, **extra):
        try:
            runner = CliRunner(mix_stderr=False)
        except TypeError:
            runner = CliRunner()
        return runner.invoke(cp.pipeline, list(args), obj=self.obj(**extra))

    def record(self, prun: str) -> dict:
        return json.loads((state_dir() / "pipelines" / f"{prun}.json").read_text())

    def write_file(self, doc: dict, name: str = "pipeline.json") -> str:
        path = self.tmp_path / name
        path.write_text(json.dumps(doc))
        return str(path)


def doc(result) -> dict:
    return json.loads(result.stdout.strip().splitlines()[-1]) if result.stdout.strip().startswith("{\"") else \
        json.loads(result.stdout)


def env_of(form: dict) -> dict:
    return {item["name"]: item["value"] for item in json.loads(form["envVars"])}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


def file_pipeline(steps: dict, params=None, pid="team-chain") -> dict:
    return {"apiVersion": cp.API_VERSION, "kind": "Pipeline", "id": pid, "version": 1, "title": "Team chain",
            "params": params or {}, "steps": steps}


# ----------------------------------------------------------------------------------------------- the planner

def test_a_cycle_is_refused(harness):
    path = harness.write_file(file_pipeline({"a": {"entry": "isaac-lab-ppo", "after": ["b"]},
                                             "b": {"entry": "isaac-lab-ppo", "after": ["a"]}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 2
    assert "cycle through a, b" in doc(result)["error"]["message"]
    assert not harness.edh.calls


def test_unknown_entries_steps_and_kinds_are_refused(harness):
    path = harness.write_file(file_pipeline({
        "train": {"entry": "gr00t-n17-finetune", "inputs": {"dataset": f"s3://{DATASETS}/groot-data/x/"}},
        "eval": {"entry": "arena-g1-velocity-eval", "inputs": {"checkpoint": "{steps.train.outputs}"}},
        "other": {"entry": "no-such-entry", "after": ["ghost"]}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 2
    error = doc(result)["error"]
    assert "expects rl-checkpoint; gr00t-n17-finetune (step train) produces gr00t-checkpoint" in error["hint"]
    assert "unknown catalog entry 'no-such-entry'" in error["hint"] and "unknown step 'ghost'" in error["hint"]
    assert not harness.edh.calls


def test_at_most_20_parents_and_20_steps(harness):
    steps = {f"s{i}": {"entry": "isaac-lab-ppo"} for i in range(3)}
    steps["last"] = {"entry": "isaac-lab-ppo", "after": ["s0", "s1", "s2"]}
    pdef = cp.parse_pipeline(file_pipeline(steps), source="test")
    with pytest.raises(lr.CatalogError, match="has 3 parents; at most 2"):
        cp.check_pipeline(pdef, harness.lock, max_parents=2)
    assert cp.check_pipeline(pdef, harness.lock)[0][-1] == "last"
    many = {f"s{i}": {"entry": "isaac-lab-ppo"} for i in range(21)}
    with pytest.raises(lr.CatalogError, match="1 to 20 steps"):
        cp.parse_pipeline(file_pipeline(many), source="test")


def test_pipeline_files_are_strict(harness, tmp_path):
    yaml_file = tmp_path / "p.yaml"
    yaml_file.write_text("apiVersion: pai.edh/job-catalog-v1\nkind: Pipeline\nid: team-chain\nversion: 1\n"
                         "title: T\nsteps:\n  a: {entry: isaac-lab-ppo, backend: off}\n")
    result = harness.run("run", str(yaml_file), "--yes", "--json")
    assert result.exit_code == 2 and "backend must be one of" in doc(result)["error"]["message"]   # 'off' is a text
    yaml_file.write_text("apiVersion: pai.edh/job-catalog-v1\nkind: Pipeline\nid: team-chain\nversion: 1\n"
                         "title: T\nsteps:\n  a: {entry: isaac-lab-ppo}\n  a: {entry: isaac-lab-ppo}\n")
    result = harness.run("run", str(yaml_file), "--yes", "--json")
    assert result.exit_code == 2 and "duplicate key 'a'" in doc(result)["error"]["message"]
    bad = file_pipeline({"a": {"entry": "isaac-lab-ppo", "retries": 3}})
    result = harness.run("run", harness.write_file(bad), "--yes", "--json")
    assert result.exit_code == 2 and "unknown key 'retries'" in doc(result)["error"]["message"]


def test_parameters_are_typed(harness):
    result = harness.run("run", "g1-velocity-train-eval", "--set", "iterations=many", "--yes", "--json")
    assert result.exit_code == 2 and "expected an integer" in doc(result)["error"]["message"]
    result = harness.run("run", "g1-velocity-train-eval", "--set", "iteration=5", "--yes", "--json")
    assert result.exit_code == 2 and "no parameter 'iteration'" in doc(result)["error"]["message"]
    result = harness.run("run", "gr00t-n17-g1-train-eval", "--yes", "--json")
    assert result.exit_code == 2 and "needs --set dataset=<value>" in doc(result)["error"]["message"]
    assert not harness.edh.posts()


def test_require_attributes_are_checked_from_the_producer_settings(harness):
    steps = copy.deepcopy(GR00T_PIPELINE["steps"])
    steps["train"]["set"]["embodiment"] = "ur3"
    path = harness.write_file(file_pipeline(steps, GR00T_PIPELINE["params"]))
    result = harness.run("run", path, "--set", f"dataset=s3://{DATASETS}/groot-data/g1/", "--yes", "--json")
    assert result.exit_code == 2
    assert "--checkpoint expects embodiment g1_dex3; step train (gr00t-n17-finetune) has embodiment ur3." in \
        doc(result)["error"]["message"]
    assert not harness.edh.posts()


def test_a_local_step_cannot_feed_a_cloud_step(harness):
    path = harness.write_file(file_pipeline({
        "train": {"entry": "isaac-lab-ppo", "backend": "local"},
        "eval": {"entry": "arena-g1-velocity-eval", "inputs": {"checkpoint": "{steps.train.outputs}"}}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 2
    assert "a cloud step cannot read them" in doc(result)["error"]["message"]
    assert not harness.edh.posts() and not harness.host.popen_calls


def test_an_entry_that_is_not_deployed_is_not_ready(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch, definitions=[definition("isaac-lab-ppo")])
    result = harness.run("run", "g1-velocity-train-eval", "--yes", "--json")
    assert result.exit_code == 4
    error = doc(result)["error"]
    assert error["step"] == "eval" and "not-deployed" in error["message"] and "catalog_enabled" in error["message"]
    assert not harness.edh.posts()


def test_eks_steps_are_refused_in_this_version(harness):
    path = harness.write_file(file_pipeline({"a": {"entry": "isaac-lab-ppo", "backend": "eks"}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 4 and "EKS front door is not available to pipelines" in doc(result)["error"]["message"]


# ----------------------------------------------------------------------------------------------- batch-dependencies

def test_all_batch_steps_are_submitted_at_once_with_dependencies(harness):
    result = harness.run("run", "g1-velocity-train-eval", "--set", "iterations=50", "--yes")
    assert result.exit_code == 0, result.output
    prun = result.stdout.strip()
    assert prun.startswith("g1-velocity-train-eval-261218-091205-")
    train_post, eval_post = harness.edh.posts()
    train_form, eval_form = train_post["form"], eval_post["form"]
    assert train_form["job_name"].startswith("isaac-lab-ppo-261218-091205-")
    assert train_form["job_definition"].endswith(":job-definition/pai-dev-isaac-lab-ppo:3")
    assert train_form["job_queue"] == "pai-dev-isaac-lab" and train_form["execution_timeout"] == "14400"
    assert "job_dependencies" not in train_form
    train_job = harness.edh.job(train_form["job_name"])
    assert eval_form["job_dependencies"] == train_job["jobId"]
    for form in (train_form, eval_form):
        assert not {"scheduling_priority", "job_attempts", "vcpus", "memory", "overrideCommands", "array_size",
                    "on_behalf_of", "owner"} & set(form)
    train_env, eval_env = env_of(train_form), env_of(eval_form)
    assert list(train_env)[:3] == ["PAI_RUN_ID", "PAI_RUN_META", "PAI_EDH_TIMEOUT_SECONDS"]
    assert train_env["MAX_ITERATIONS"] == "50" and train_env["TASK"] == "Isaac-Velocity-Flat-G1-v0"
    assert eval_env["DATA_BUCKET"] == OUTPUTS_BUCKET
    assert eval_env["CHECKPOINT_PREFIX"] == f"edh-runs/isaac-lab-ppo/{train_form['job_name']}/"
    meta = json.loads(eval_env["PAI_RUN_META"])
    assert meta["pipeline"] == prun and meta["step"] == "eval" and meta["parents"] == [train_form["job_name"]]
    assert meta["by"] == USER and meta["submitted"] == "2026-12-18T09:12:05Z"
    record = harness.record(prun)
    assert record["mode"] == "batch-dependencies" and record["schema"] == "pai.edh.pipeline-run/v1"
    assert [record["steps"][n]["state"] for n in ("train", "eval")] == ["submitted", "submitted"]
    assert record["steps"]["eval"]["job_id"] == harness.edh.job(eval_form["job_name"])["jobId"]
    assert list(record["steps"]) == ["train", "eval"] and record["steps"]["eval"]["after"] == ["train"]
    assert record["pipeline"] == {"id": "g1-velocity-train-eval", "version": 1,
                                  "digest": _digest("g1-velocity-train-eval"), "file": None}
    assert not harness.edh.listings()                                 # no watch: no job listing after the submits
    assert "status:  pai edh pipeline status" in result.stderr


def test_a_dry_run_shows_the_exact_requests_and_writes_nothing(harness):
    result = harness.run("run", "g1-velocity-train-eval", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["dry_run"] is True and data["mode"] == "batch-dependencies"
    assert set(data["requests"]) == {"train", "eval"}
    assert data["requests"]["train"]["execution_timeout"] == "14400"
    assert data["price"]["expected"] == pytest.approx(round((45 * 60) / 3600 * 3.00424, 2) +
                                                      round((30 * 60) / 3600 * 3.00424, 2))
    assert data["price"]["cap"] == pytest.approx(round(2 * (4 * 3600 + 900) / 3600 * 3.00424, 2) +
                                                 round(2 * (3600 + 1200) / 3600 * 3.00424, 2))
    assert {c["method"] for c in harness.edh.calls} == {"GET"}
    assert not (state_dir() / "pipelines").exists() and not (state_dir() / "runs").exists()


def test_a_confirmation_is_needed_without_yes(harness):
    result = harness.run("run", "g1-velocity-train-eval")
    assert result.exit_code == 2 and "pass --yes" in result.stderr
    assert not harness.edh.posts()


def test_watch_follows_every_step_to_success(harness):
    def script(clock):
        jobs = harness.edh.jobs
        if len(clock.sleeps) == 1:
            harness.edh.set(jobs[0], "RUNNING")
        elif len(clock.sleeps) == 2:
            harness.edh.set(jobs[0], "SUCCEEDED", exit_code=0)
        elif len(clock.sleeps) == 3:
            harness.edh.set(jobs[1], "SUCCEEDED", exit_code=0)

    harness.clock.script = script
    result = harness.run("run", "g1-velocity-train-eval", "--watch", "--yes", "--json")
    assert result.exit_code == 0, result.output
    lines = [json.loads(line) for line in result.stdout.strip().splitlines()]
    final = lines[-1]
    assert final["ok"] is True and final["data"]["state"] == "succeeded"
    events = [line["data"] for line in lines[:-1]]
    assert {"step": "train", "state": "running"}.items() <= next(
        e for e in events if e["step"] == "train" and e["state"] == "running").items()
    times = [c["time"] for c in harness.edh.listings()]
    assert len(times) >= 3 and all((b - a).total_seconds() >= cp.POLL_SECONDS for a, b in zip(times[1:], times[2:]))


def test_a_failed_step_exits_10_and_its_dependants_fail_with_it(harness):
    def script(clock):
        harness.edh.set(harness.edh.jobs[0], "FAILED", exit_code=1, reason="Essential container in task exited")

    harness.clock.script = script
    result = harness.run("run", "g1-velocity-train-eval", "--watch", "--yes", "--json")
    assert result.exit_code == 10
    final = json.loads(result.stdout.strip().splitlines()[-1])
    assert final["error"]["code"] == "run-failed" and final["error"]["step"] == "train"
    assert final["error"]["kind"] == "exit-code"
    steps = {s["step"]: s for s in final["data"]["steps"]}
    assert steps["eval"]["state"] == "failed" and steps["eval"]["kind"] == "dependency-failed"
    assert not harness.edh.deletes()


def test_ctrl_c_while_watching_cancels_nothing(harness):
    def script(clock):
        raise KeyboardInterrupt

    harness.clock.script = script
    result = harness.run("run", "g1-velocity-train-eval", "--watch", "--yes", "--json")
    assert result.exit_code == 130
    error = json.loads(result.stdout.strip().splitlines()[-1])["error"]
    assert error["code"] == "interrupted" and "pai edh pipeline resume" in error["hint"]
    assert not harness.edh.deletes()
    prun = error["hint"].split("resume ", 1)[1].split()[0]
    assert harness.record(prun)["steps"]["train"]["state"] == "submitted"


def test_a_lost_reply_is_found_by_its_name(harness):
    harness.edh.post_modes = ["lost"]
    result = harness.run("run", "g1-velocity-train-eval", "--yes", "--json")
    assert result.exit_code == 0, result.output
    body = doc(result)
    assert any("found the submitted job by its name" in w for w in body["warnings"])
    assert len(harness.edh.posts()) == 2                              # the first POST is never repeated
    eval_form = harness.edh.posts()[1]["form"]
    assert eval_form["job_dependencies"] == harness.edh.jobs[0]["jobId"]


def test_a_refused_submit_stops_and_resume_retries_the_same_run_id(harness):
    harness.edh.post_modes = [(500, {"success": False, "message": "Unable to submit job: AccessDeniedException"})]
    result = harness.run("run", "g1-velocity-train-eval", "--yes", "--json")
    assert result.exit_code == 5
    error = doc(result)["error"]
    assert error["step"] == "train" and "OP-I2" in error["hint"] and "pai edh pipeline resume" in error["hint"]
    prun = error["hint"].rsplit("resume ", 1)[1].strip()
    record = harness.record(prun)
    train_id = record["steps"]["train"]["run_id"]
    assert record["steps"]["train"]["state"] == "failed" and record["steps"]["train"]["job_id"] is None
    assert {s["step"]: s["kind"] for s in doc(result)["data"]["steps"]}["train"] == "submit-failed"
    assert record["steps"]["eval"]["state"] == "pending"
    result = harness.run("resume", prun, "--yes", "--json")
    assert result.exit_code == 0, result.output
    forms = [c["form"] for c in harness.edh.posts()]
    assert forms[1]["job_name"] == train_id                           # never ran: the same run id
    assert forms[2]["job_dependencies"] == harness.edh.job(train_id)["jobId"]


# ----------------------------------------------------------------------------------------------- resume

def test_resume_reruns_the_failed_steps_with_new_run_ids(harness):
    first = harness.run("run", "g1-velocity-train-eval", "--yes")
    prun = first.stdout.strip()
    old_train, old_eval = (c["form"]["job_name"] for c in harness.edh.posts())
    harness.edh.set(harness.edh.job(old_train), "FAILED", exit_code=1, reason="Essential container in task exited")
    assert harness.edh.job(old_eval)["status"] == "FAILED"            # AWS Batch failed the dependant
    harness.clock.now += timedelta(minutes=30)
    result = harness.run("resume", prun, "--yes", "--json")
    assert result.exit_code == 0, result.output
    new_train, new_eval = (c["form"] for c in harness.edh.posts()[2:])
    assert new_train["job_name"] != old_train and new_eval["job_name"] != old_eval
    assert env_of(new_eval)["CHECKPOINT_PREFIX"] == f"edh-runs/isaac-lab-ppo/{new_train['job_name']}/"
    assert new_eval["job_dependencies"] == harness.edh.job(new_train["job_name"])["jobId"]
    record = harness.record(prun)
    assert record["steps"]["train"]["previous_run_ids"] == [old_train]
    assert record["steps"]["eval"]["previous_run_ids"] == [old_eval]
    assert json.loads(env_of(new_eval)["PAI_RUN_META"])["parents"] == [new_train["job_name"]]


def test_resume_finds_a_submission_whose_reply_was_lost(harness):
    harness.edh.post_modes = ["lost-hidden"]                          # submitted, reply lost, not yet listed
    result = harness.run("run", "g1-velocity-train-eval", "--yes", "--json")
    assert result.exit_code == 7
    prun = doc(result)["error"]["hint"].rsplit("resume ", 1)[1].strip()
    record = harness.record(prun)
    assert record["steps"]["train"]["state"] == "submitted" and record["steps"]["train"]["job_id"] is None
    assert len(harness.edh.posts()) == 1
    harness.edh.lagging.clear()                                       # EDH lists it now
    result = harness.run("resume", prun, "--yes", "--json")
    assert result.exit_code == 0, result.output
    posts = harness.edh.posts()
    assert len(posts) == 2                                            # only eval was submitted
    train_job = harness.edh.jobs[0]
    assert posts[1]["form"]["job_name"].startswith("arena-g1-velocity-eval-")
    assert posts[1]["form"]["job_dependencies"] == train_job["jobId"]
    assert harness.record(prun)["steps"]["train"]["job_id"] == train_job["jobId"]


def test_resume_with_nothing_to_do(harness):
    first = harness.run("run", "g1-velocity-train-eval", "--yes")
    prun = first.stdout.strip()
    for job in harness.edh.jobs:
        harness.edh.set(job, "SUCCEEDED", exit_code=0)
    result = harness.run("resume", prun, "--yes", "--json")
    assert result.exit_code == 0
    assert doc(result)["data"]["state"] == "succeeded" and doc(result)["data"]["resumed"] == []
    assert len(harness.edh.posts()) == 2


def test_resume_waits_while_a_dependant_still_waits_on_a_failed_step(harness):
    first = harness.run("run", "g1-velocity-train-eval", "--yes")
    prun = first.stdout.strip()
    train = harness.edh.jobs[0]
    train["status"], train["statusReason"] = "FAILED", "Essential container in task exited"   # eval not failed yet
    result = harness.run("resume", prun, "--yes", "--json")
    assert result.exit_code == 8
    assert "still waits on step train" in doc(result)["error"]["message"]
    assert len(harness.edh.posts()) == 2


# ----------------------------------------------------------------------------------------------- driver mode

def _driver_file(harness) -> str:
    return harness.write_file(file_pipeline({
        "train": {"entry": "isaac-lab-ppo", "preset": "smoke"},
        "replay": {"entry": "ppo-replay", "backend": "local", "inputs": {"checkpoint": "{steps.train.outputs}"}}}))


def test_driver_mode_submits_what_can_start_and_exits(harness):
    result = harness.run("run", _driver_file(harness), "--yes", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["mode"] == "driver"
    steps = {s["step"]: s for s in data["steps"]}
    assert steps["train"]["state"] == "submitted" and steps["replay"]["state"] == "pending"
    assert len(harness.edh.posts()) == 1 and not harness.host.popen_calls


def test_driver_mode_runs_the_local_step_after_its_producer_succeeded(harness):
    first = harness.run("run", _driver_file(harness), "--yes")
    prun = first.stdout.strip()
    train_name = harness.edh.posts()[0]["form"]["job_name"]
    harness.edh.set(harness.edh.job(train_name), "SUCCEEDED", exit_code=0)
    result = harness.run("resume", prun, "--watch", "--yes", "--json")
    assert result.exit_code == 0, result.output
    call = harness.host.popen_calls[0]
    assert call["env"]["CHECKPOINT_S3_URI"] == f"s3://{OUTPUTS_BUCKET}/edh-runs/isaac-lab-ppo/{train_name}/"
    assert call["env"]["PAI_BACKEND"] == "local" and "PAI_EDH_TOKEN" not in call["env"]
    meta = json.loads(call["env"]["PAI_RUN_META"])
    assert meta["pipeline"] == prun and meta["step"] == "replay"
    record = harness.record(prun)
    assert record["steps"]["replay"]["state"] == "succeeded"
    replay_record = json.loads((state_dir() / "runs" / f"{record['steps']['replay']['run_id']}.json").read_text())
    assert replay_record["backend"]["kind"] == "local" and replay_record["pipeline"] == {"run_id": prun,
                                                                                         "step": "replay"}
    assert {s["step"]: s for s in doc(result)["data"]["steps"]}["replay"]["outputs"] == \
        replay_record["outputs"]["local_dir"]
    assert len(harness.edh.posts()) == 1                              # nothing was submitted again


def test_driver_mode_watch_waits_for_the_batch_producer(harness):
    def script(clock):
        if harness.edh.jobs:
            harness.edh.set(harness.edh.jobs[0], "SUCCEEDED", exit_code=0)

    harness.clock.script = script
    result = harness.run("run", _driver_file(harness), "--watch", "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert len(harness.host.popen_calls) == 1
    assert json.loads(result.stdout.strip().splitlines()[-1])["data"]["state"] == "succeeded"


def test_a_failed_local_step_exits_10(harness):
    harness.host.exit_code = 3
    path = harness.write_file(file_pipeline({
        "train": {"entry": "isaac-lab-ppo", "backend": "local"},
        "replay": {"entry": "ppo-replay", "backend": "local", "inputs": {"checkpoint": "{steps.train.outputs}"}}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 10
    error = doc(result)["error"]
    assert error["step"] == "train" and error["kind"] == "exit-code"
    steps = {s["step"]: s for s in doc(result)["data"]["steps"]}
    assert steps["replay"]["state"] == "skipped" and steps["replay"]["kind"] == "dependency-failed"
    assert len(harness.host.popen_calls) == 1 and not harness.edh.posts()


def test_a_local_producer_feeds_a_local_consumer(harness):
    path = harness.write_file(file_pipeline({
        "train": {"entry": "isaac-lab-ppo", "backend": "local"},
        "replay": {"entry": "ppo-replay", "backend": "local", "inputs": {"checkpoint": "{steps.train.outputs}"}}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 0, result.output
    train_call, replay_call = harness.host.popen_calls
    train_dir = {s["step"]: s for s in doc(result)["data"]["steps"]}["train"]["outputs"]
    volumes = [replay_call["argv"][i + 1] for i, a in enumerate(replay_call["argv"]) if a == "--volume"]
    assert f"{train_dir}/outputs/0:/opt/ml/checkpoint:ro" in volumes
    assert replay_call["env"]["CHECKPOINT_DIR"] == "/opt/ml/checkpoint"
    assert "CHECKPOINT_S3_URI" not in replay_call["env"]


# ----------------------------------------------------------------------------------------------- cancel, status

def test_cancel_terminates_only_jobs_in_the_callers_listing(harness):
    first = harness.run("run", "g1-velocity-train-eval", "--yes")
    prun = first.stdout.strip()
    refused = harness.run("cancel", prun)
    assert refused.exit_code == 2 and not harness.edh.deletes()
    record_path = state_dir() / "pipelines" / f"{prun}.json"
    record = json.loads(record_path.read_text())
    foreign = harness.edh.foreign_job("someone-elses-job")
    record["steps"]["eval"]["job_id"] = foreign["jobId"]              # a record that points at another user's job
    lr.write_private_json(record_path, record)
    result = harness.run("cancel", prun, "--yes", "--json")
    assert result.exit_code == 0, result.output
    deletes = harness.edh.deletes()
    assert [d["form"]["job_id"] for d in deletes] == [harness.edh.jobs[0]["jobId"]]
    assert deletes[0]["form"]["reason"] == f"Cancelled with pai edh pipeline by {USER}"
    data = doc(result)["data"]
    assert data["cancelled"] == ["train"] and data["refused"] == ["eval"]
    assert foreign["status"] != "FAILED"


def test_cancel_marks_steps_that_did_not_start(harness):
    first = harness.run("run", _driver_file(harness), "--yes")
    prun = first.stdout.strip()
    result = harness.run("cancel", prun, "--yes", "--json")
    assert result.exit_code == 0, result.output
    steps = {s["step"]: s for s in doc(result)["data"]["steps"]}
    assert steps["train"]["state"] == "cancelled" and steps["replay"]["state"] == "cancelled"
    assert len(harness.edh.deletes()) == 1


def test_status_shows_the_steps_and_where_the_failed_log_is(harness):
    first = harness.run("run", "g1-velocity-train-eval", "--yes")
    prun = first.stdout.strip()
    harness.edh.set(harness.edh.jobs[0], "FAILED", exit_code=124, reason="Essential container in task exited")
    result = harness.run("status", "@last", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["prun_id"] == prun and data["state"] == "failed"
    steps = {s["step"]: s for s in data["steps"]}
    assert steps["train"]["kind"] == "timeout" and steps["eval"]["kind"] == "dependency-failed"
    assert data["log_tail"]["step"] == "train" and "pai edh batch logs" in data["log_tail"]["where"]
    text = harness.run("status", prun[:30])
    assert text.exit_code == 0 and "timeout" in text.stdout and "resume:" in text.stderr


def test_list_and_show(harness):
    harness.run("run", "g1-velocity-train-eval", "--yes")
    listed = harness.run("list", "--json")
    assert listed.exit_code == 0
    data = doc(listed)["data"]
    assert [p["id"] for p in data["pipelines"]] == ["g1-velocity-train-eval", "gr00t-n17-g1-train-eval"]
    assert data["runs"][0]["pipeline"] == "g1-velocity-train-eval"
    shown = harness.run("show", "g1-velocity-train-eval", "--json")
    assert shown.exit_code == 0
    steps = doc(shown)["data"]["steps"]
    assert [s["step"] for s in steps] == ["train", "eval"] and steps[1]["after"] == ["train"]
    assert doc(shown)["data"]["mode"] == "batch-dependencies"


# ----------------------------------------------------------------------------------------------- records, units

def test_records_are_owner_only_and_hold_no_token(harness):
    result = harness.run("run", "g1-velocity-train-eval", "--yes")
    assert result.exit_code == 0
    folder = state_dir()
    files = [p for p in folder.rglob("*.json")]
    assert len(files) == 3                                            # the pipeline record and two run records
    for path in files:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert TOKEN not in path.read_text()
    assert stat.S_IMODE(os.stat(folder / "pipelines").st_mode) == 0o700
    run_record = json.loads(next((folder / "runs").glob("arena-*.json")).read_text())
    assert run_record["schema"] == "pai.edh.run/v1" and run_record["source"]["tool"] == "pipeline"
    assert run_record["pipeline"]["step"] == "eval" and run_record["edh"]["job_id"]
    assert run_record["request"]["job_dependencies"] == harness.edh.jobs[0]["jobId"]
    assert run_record["state"] == "submitted" and run_record["submitted_at"] == "2026-12-18T09:12:05Z"
    assert run_record["dependencies"] == [harness.edh.jobs[0]["jobId"]]
    assert run_record["entry"] == {"id": "arena-g1-velocity-eval", "version": 1,
                                   "digest": _digest("arena-g1-velocity-eval")[7:19], "origin": "builtin"}


def test_derive_fills_an_input_from_the_producer_step(harness):
    result = harness.run("run", "gr00t-n17-g1-train-eval", "--set", f"dataset=s3://{DATASETS}/groot-data/g1/",
                         "--set", "steps=100", "--yes")
    assert result.exit_code == 0, result.output
    train_form, gate_form = (c["form"] for c in harness.edh.posts())
    assert env_of(train_form)["DATASET_S3_URI"] == f"s3://{DATASETS}/groot-data/g1/"
    gate = env_of(gate_form)
    assert gate["START_POSE_S3_URI"] == f"s3://{DATASETS}/groot-data/g1/data/chunk-000/episode_000000.parquet"
    assert gate["CHECKPOINT_S3_URI"] == f"s3://{OUTPUTS_BUCKET}/edh-runs/gr00t-n17-finetune/{train_form['job_name']}/"
    assert gate["MODE"] == "gate0" and env_of(train_form)["MAX_STEPS"] == "100"


def test_legacy_definitions_get_rendered_output_variables(tmp_path, monkeypatch):
    legacy = [definition("isaac-lab-ppo", run_contract=False),
              definition("arena-g1-velocity-eval", image=IMAGE_ARENA)]
    harness = Harness(tmp_path, monkeypatch, definitions=legacy, runs={"outputs_bucket": OUTPUTS_BUCKET})
    result = harness.run("run", "g1-velocity-train-eval", "--yes", "--json")
    assert result.exit_code == 0, result.output
    train_form = harness.edh.posts()[0]["form"]
    env = env_of(train_form)
    assert env["CHECKPOINT_BUCKET"] == OUTPUTS_BUCKET
    assert env["CHECKPOINT_PREFIX"] == f"edh-runs/isaac-lab-ppo/{train_form['job_name']}"
    assert any("ready (legacy)" in w for w in doc(result)["warnings"])


def test_a_batch_state_classifies_the_failure_kinds():
    def job(status, reason=None, code=None):
        return {"status": status, "statusReason": reason, "container": {"exitCode": code}}

    assert cp.batch_state(job("RUNNABLE"))[:3] == ("submitted", None, "waiting for capacity")
    assert cp.batch_state(job("FAILED", "Dependent Job failed"))[1] == "dependency-failed"
    assert cp.batch_state(job("FAILED", "x", 124))[:2] == ("timed-out", "timeout")
    assert cp.batch_state(job("FAILED", "x", 64))[1] == "run-id-conflict"
    assert cp.batch_state(job("FAILED", "CannotPullContainerError: denied"))[1] == "image-pull"
    assert cp.batch_state(job("FAILED", "Host EC2 (instance i-1) terminated."))[1] == "host-terminated"
    assert cp.batch_state(job("FAILED", "MISCONFIGURATION:JOB_RESOURCE_REQUIREMENT"))[1] == "unschedulable"
    assert cp.batch_state(job("FAILED", "Cancelled with pai edh pipeline by jdoe"))[:2] == ("cancelled", "cancelled")
    assert cp.batch_state(job("FAILED", "Essential container in task exited", 1))[1] == "exit-code"


def test_the_environment_budget_is_enforced(harness):
    lock = harness.lock
    compiled = lock["entries"]["isaac-lab-ppo"]["compiled"]
    compiled["settings"]["task"]["max_length"] = 2048
    compiled["settings"]["task"]["pattern"] = "^Isaac-.*$"
    entry = lr.find_entry(lock, "isaac-lab-ppo")
    preset, values = lr.resolve_settings(entry, "smoke", {"task": "Isaac-" + "v" * 2040})
    values["task"] = values["task"] * 2
    request = lr.RunRequest(entry=entry, run_id="isaac-lab-ppo-261218-091205-0001", preset=preset, settings=values,
                            inputs={}, max_runtime_s=1800, meta=lr.run_meta(preset=preset))
    ready = {"definition": definition("isaac-lab-ppo"), "queue": queue("pai-dev-isaac-lab"),
             "contract": {"v": 1}}
    with pytest.raises(lr.CatalogError, match="at most 4096"):
        cp.BatchSteps(None, lr.Out("t", True)).form(request, ready, dependencies=[], bucket=OUTPUTS_BUCKET)


# ----------------------------------------------------------------------------------------------- robustness

def test_two_commands_never_drive_the_same_pipeline_run(harness):
    first = harness.run("run", "g1-velocity-train-eval", "--yes")
    prun = first.stdout.strip()
    harness.edh.set(harness.edh.jobs[0], "FAILED", exit_code=1)
    before = harness.record(prun)
    with cp.record_lock(prun) as held:                               # another terminal is resuming it
        assert held
        busy = harness.run("resume", prun, "--yes", "--json")
        assert busy.exit_code == 8 and "another pai edh command" in doc(busy)["error"]["message"]
        shown = harness.run("status", prun, "--json")
        assert shown.exit_code == 0 and doc(shown)["data"]["state"] == "failed"
        assert harness.record(prun) == before                         # status wrote nothing
        assert harness.run("cancel", prun, "--yes", "--json").exit_code == 8
    assert len(harness.edh.posts()) == 2 and not harness.edh.deletes()


def test_watch_survives_a_transient_listing_failure(harness):
    def script(clock):
        if len(clock.sleeps) == 1:
            harness.edh.listing_errors = 1
        if len(clock.sleeps) >= 2:
            for job in harness.edh.jobs:
                harness.edh.set(job, "SUCCEEDED", exit_code=0)

    harness.clock.script = script
    result = harness.run("run", "g1-velocity-train-eval", "--watch", "--yes", "--json")
    assert result.exit_code == 0, result.output
    final = json.loads(result.stdout.strip().splitlines()[-1])
    assert final["data"]["state"] == "succeeded"
    assert any("did not answer the job listing" in w for line in result.stdout.strip().splitlines()
               for w in json.loads(line)["warnings"])


def test_a_job_in_a_disabled_queue_is_not_lost(harness):
    first = harness.run("run", "g1-velocity-train-eval", "--yes")
    prun = first.stdout.strip()
    for job in harness.edh.jobs:
        harness.edh.hidden.add(job["jobId"])                         # the queue was disabled: not in the listing
    def script(clock):
        if len(clock.sleeps) == 6:
            for job in harness.edh.jobs:
                harness.edh.hidden.discard(job["jobId"])
                harness.edh.set(job, "SUCCEEDED", exit_code=0)

    harness.clock.script = script
    result = harness.run("resume", prun, "--watch", "--yes", "--json")
    assert result.exit_code == 0, result.output
    queue_lookups = [c for c in harness.edh.listings() if c["params"].get("job_queue")]
    assert queue_lookups                                              # looked in the step's own queue first
    assert harness.record(prun)["steps"]["train"]["state"] == "succeeded"


def test_a_dry_run_names_where_the_dependencies_go(harness):
    result = harness.run("run", "g1-velocity-train-eval", "--dry-run", "--json")
    assert result.exit_code == 0
    requests = doc(result)["data"]["requests"]
    assert "job_dependencies" not in requests["train"]
    assert requests["eval"]["job_dependencies"] == "<job id of step train>"
    text = harness.run("run", "g1-velocity-train-eval", "--dry-run")
    assert text.exit_code == 0 and '"job_dependencies": "<job id of step train>"' in text.stdout
    assert "nothing was submitted or written" in text.stderr


def test_a_local_step_whose_command_ended_is_run_again_by_resume(harness):
    path = harness.write_file(file_pipeline({"train": {"entry": "isaac-lab-ppo", "backend": "local"}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 0
    prun = doc(result)["data"]["prun_id"]
    record_path = state_dir() / "pipelines" / f"{prun}.json"
    record = json.loads(record_path.read_text())
    record["steps"]["train"]["state"] = "running"                     # as a crashed command leaves it
    lr.write_private_json(record_path, record)
    old_run = record["steps"]["train"]["run_id"]
    resumed = harness.run("resume", prun, "--yes", "--json")
    assert resumed.exit_code == 0, resumed.output
    body = doc(resumed)
    assert any("ended without recording the outcome" in w and f"podman stop {old_run}" in w for w in body["warnings"])
    step = harness.record(prun)["steps"]["train"]
    assert step["state"] == "succeeded" and step["run_id"] != old_run
    assert step["previous_run_ids"] == [old_run]


def test_a_failed_pull_in_a_local_step_is_recorded(harness):
    real_run = harness.host.run

    def missing_image(argv, **kwargs):
        if os.path.basename(argv[0]) == "podman" and list(argv[1:3]) == ["image", "inspect"]:
            return subprocess.CompletedProcess(argv, 1, "", "")
        return real_run(argv, **kwargs)

    harness.host.run = missing_image
    harness.session = FakeSession(method=None)                       # no AWS credentials to pull with
    path = harness.write_file(file_pipeline({"train": {"entry": "isaac-lab-ppo", "backend": "local"}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 3
    error = doc(result)["error"]
    assert error["step"] == "train"
    prun = doc(result)["data"]["prun_id"]
    step = harness.record(prun)["steps"]["train"]
    assert step["state"] == "failed" and doc(result)["data"]["steps"][0]["kind"] == "not-started"
    assert not harness.host.popen_calls
    resumed = harness.run("resume", prun, "--yes", "--json")          # nothing ran: the same run id again
    assert resumed.exit_code == 3 and harness.record(prun)["steps"]["train"]["run_id"] == step["run_id"]


def test_steps_list_settings_in_catalog_order(harness):
    entry = harness.lock["entries"]["isaac-lab-ppo"]["compiled"]
    entry["order"] = {"settings": ["task", "num_envs", "max_iterations", "framework"]}
    result = harness.run("run", "g1-velocity-train-eval", "--yes")
    assert result.exit_code == 0, result.output
    names = list(env_of(harness.edh.posts()[0]["form"]))
    assert names[3:7] == ["TASK", "NUM_ENVS", "MAX_ITERATIONS", "FRAMEWORK"]   # the order `pai edh run` sends


def test_independent_steps_keep_their_file_order(harness):
    path = harness.write_file(file_pipeline({"zeta": {"entry": "isaac-lab-ppo"}, "alpha": {"entry": "isaac-lab-ppo"}}))
    result = harness.run("run", path, "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert [s["step"] for s in doc(result)["data"]["steps"]] == ["zeta", "alpha"]
    assert [c["form"]["job_name"][:13] for c in harness.edh.posts()] == ["isaac-lab-ppo", "isaac-lab-ppo"]
    assert list(harness.record(doc(result)["data"]["prun_id"])["steps"]) == ["zeta", "alpha"]



def test_the_records_match_the_committed_schemas(harness):
    schema = pytest.importorskip("pai.edh.catalog.schema")
    folder = Path(__file__).resolve().parents[2] / "edh-on-aws" / "catalog" / "schema"
    if not (folder / "pipeline-run.v1.schema.json").is_file():
        pytest.skip("the record schemas are not in this checkout")
    registry = schema.Registry.from_dir(folder)
    first = harness.run("run", "g1-velocity-train-eval", "--yes")
    harness.edh.set(harness.edh.jobs[0], "FAILED", exit_code=1)
    harness.run("resume", first.stdout.strip(), "--yes")
    path = harness.write_file(file_pipeline({"train": {"entry": "isaac-lab-ppo", "backend": "local"}}))
    assert harness.run("run", path, "--yes").exit_code == 0
    records = sorted((state_dir() / "pipelines").glob("*.json"))
    assert len(records) == 2
    for record in records:
        assert registry.validate(json.loads(record.read_text()), "urn:pai:edh:pipeline-run-v1") == [], record.name


def test_resume_refuses_a_pipeline_file_that_changed(harness, monkeypatch, tmp_path):
    doc_ = file_pipeline({"train": {"entry": "isaac-lab-ppo"},
                          "eval": {"entry": "arena-g1-velocity-eval", "inputs": {"checkpoint": "{steps.train.outputs}"}}})
    path = harness.write_file(doc_, "chain.json")
    first = harness.run("run", path, "--yes")
    prun = first.stdout.strip()
    harness.edh.set(harness.edh.jobs[0], "FAILED", exit_code=1)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)                                       # the record keeps the file's full path
    assert harness.record(prun)["pipeline"]["file"] == str(Path(path).resolve())
    doc_["steps"]["train"]["preset"] = "smoke"
    Path(path).write_text(json.dumps(doc_))
    result = harness.run("resume", prun, "--yes", "--json")
    assert result.exit_code == 8 and "changed since pipeline run" in doc(result)["error"]["message"]
    assert len(harness.edh.posts()) == 2
    shown = harness.run("status", prun, "--json")                     # status needs only the record
    assert shown.exit_code == 0 and doc(shown)["data"]["state"] == "failed"
