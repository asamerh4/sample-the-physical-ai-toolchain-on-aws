"""Tests for `pai edh catalog` and `pai edh run` (pai/edh/cmd_run.py).

Offline: the real ``EdhClient`` talks to a fake EDH transport that serves job definitions and queues rendered the
way the catalog's Terraform renders them, a scripted job listing and EDH 26.11.0's submit sentence. AWS is a fake
session (prices, run records); the EKS front door is a fake ``pai.edh.eks_backend`` module where a test needs one.
Both directions are covered: the engineer's runs go out exactly as EDH expects; values out of range, secrets,
undeployed or unready backends, stale plans and drift are refused with nothing sent.

The harness at the top (``make_lock``, ``Harness``, ``FakeSession``) is shared with ``test_runs.py``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import sys
import types
import urllib.parse
from datetime import datetime, timedelta, timezone

import click
import pytest
from click.testing import CliRunner

from pai.edh import cmd_batch, cmd_run, cmd_runs, pricing
from pai.edh.client import EdhClient, EdhTransportError
from pai.edh.config import EdhSettings
from pai.edh.credentials import TokenStore

TOKEN = "edh_" + "R" * 48
USER = "jdoe"
CLUSTER = "edh-demo"
REGION = "eu-west-1"
ACCOUNT = "111122223333"
API = "/api/containers/batch"
OUTPUTS = "example-checkpoints"
RECORDS = "example-run-records"
MODELS = "example-models"
DATASETS = "example-datasets"
IMAGE = "registry.example.com/physical-ai/isaac-lab@sha256:" + "3f9c0a1b2c3d" * 5 + "3f9c"
GR00T_IMAGE = "registry.example.com/physical-ai/gr00t-training@sha256:" + "a1b2c3d4e5f6" * 5 + "a1b2"
NOW = datetime(2026, 12, 18, 9, 12, 5, tzinfo=timezone.utc)
JOB_ID = "6f1c2a3b-0000-4000-8000-0000000000c1"
OTHER_JOB = "6f1c2a3b-0000-4000-8000-0000000000c2"


# =============================================================================================================
# The catalog lock (compiled entries in the lock's canonical shape: sorted keys plus the compiler's order lists)
# =============================================================================================================

def _digest(compiled: dict) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(compiled, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _item(compiled: dict, docs: dict) -> dict:
    return {"version": compiled["version"], "digest": _digest(compiled), "origin": "builtin", "docs": docs,
            "compiled": compiled}


def _policy():
    return {"allow_command_override": False, "allow_unlisted_env": False}


GPU_CHECK = {
    "id": "gpu-check", "version": 1, "family": "platform", "category": "check", "enabled_by_default": True,
    "image": {"key": "isaac-lab", "contract": "v1", "requires_contract": False, "requires_features": []},
    "entrypoint": {"cmd": ["bash", "-c", "nvidia-smi && echo PAI_GPU_CHECK ok"]},
    "resources": {"gpus": 1, "vcpus": 4, "memory_mib": 16384, "shm_mib": 1024},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab", "retry_on_host_failure": True},
                 "eks": {"pool": "gpu", "cpu": 4, "memory_gib": 16}, "local": {"supported": True}},
    "settings": {}, "inputs": {}, "constants": {}, "rules": [], "produces": [], "next": [], "policy": _policy(),
    "presets": {"default": {"settings": {}, "max_runtime": "15m", "expected": {"duration": "2m", "source": "inferred"}}},
    "default_preset": "default", "portal_preset": "default",
    "limits": {"max_runtime": "30m", "startup_allowance": "15m"},
    "outputs": {"metrics": {"log_pattern": "^PAI_GPU_CHECK ok (?P<gpu>.+)$", "result": "GPU {gpu}"}},
}

ISAAC = {
    "id": "isaac-lab-ppo", "version": 1, "family": "isaac-lab", "category": "training", "enabled_by_default": True,
    "image": {"key": "isaac-lab", "contract": "v1", "requires_contract": False, "requires_features": []},
    "entrypoint": {"cmd": ["batch-train"]},
    "resources": {"gpus": 1, "vcpus": 16, "memory_mib": 60000, "shm_mib": 16384, "scratch_gib": 100},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab", "retry_on_host_failure": True},
                 "eks": {"pool": "gpu", "cpu": 14, "memory_gib": 100},
                 "local": {"supported": True, "min_gpu_memory_gib": 24, "collect": ["/tmp/checkpoints"]}},
    "settings": {
        "framework": {"env": "FRAMEWORK", "type": "enum", "choices": ["rsl_rl", "skrl", "rl_games"], "default": "rsl_rl",
                      "flag": "--framework"},
        "max_iterations": {"env": "MAX_ITERATIONS", "type": "integer", "min": 1, "max": 100000, "default": 1500,
                           "unit": "iterations", "flag": "--max-iterations"},
        "num_envs": {"env": "NUM_ENVS", "type": "integer", "min": 1, "max": 65536, "default": 4096,
                     "flag": "--num-envs"},
        "task": {"env": "TASK", "type": "string", "pattern": "^Isaac-[A-Za-z0-9-]+-v[0-9]+$", "max_length": 120,
                 "default": "Isaac-Velocity-Flat-G1-v0", "flag": "--task"},
    },
    "order": {"settings": ["task", "num_envs", "max_iterations", "framework"], "inputs": [], "presets": ["smoke", "full"]},
    "inputs": {},
    "constants": {"PROC_PER_NODE": "1", "AWS_REGION": "{aws.region}"},
    "rules": [], "policy": _policy(),
    "presets": {
        "full": {"settings": {}, "max_runtime": "4h", "expected": {"duration": "30m", "source": "documented"}},
        "smoke": {"settings": {"max_iterations": 10, "num_envs": 256}, "max_runtime": "30m",
                  "expected": {"duration": "8m", "source": "inferred"}},
    },
    "default_preset": "smoke", "portal_preset": "smoke",
    "limits": {"max_runtime": "8h", "startup_allowance": "15m"},
    "outputs": {
        "env": {"CHECKPOINT_BUCKET": "{outputs.bucket}", "CHECKPOINT_PREFIX": "{outputs.prefix}"},
        "local_dir": "/tmp/checkpoints", "collect_on_failure": ["/tmp/checkpoints"],
        "artifacts": [{"name": "policy", "glob": "rsl_rl/**/model_*.pt", "kind": "rl-checkpoint"},
                      {"name": "params", "glob": "rsl_rl/**/params/*.yaml"}],
        "progress": {"log_pattern": "Learning iteration (?P<current>[0-9]+)/(?P<total>[0-9]+)", "unit": "iteration"},
    },
    "produces": [{"kind": "rl-checkpoint", "attributes": {"framework": "{settings.framework}", "task": "{settings.task}"}}],
    "next": [{"entry": "arena-g1-velocity-eval", "input": "checkpoint",
              "when": {"framework": "rsl_rl", "task": "Isaac-Velocity-Flat-G1-v0"}}],
}

ARENA = {
    "id": "arena-g1-velocity-eval", "version": 1, "family": "arena", "category": "evaluation",
    "enabled_by_default": True,
    "image": {"key": "arena-g1-velocity", "contract": "v1", "requires_contract": True, "requires_features": []},
    "entrypoint": {"cmd": []},
    "resources": {"gpus": 1, "vcpus": 16, "memory_mib": 122880},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab", "retry_on_host_failure": True},
                 "eks": {"pool": "gpu", "cpu": 14, "memory_gib": 110}, "local": {"supported": False}},
    "settings": {"num_episodes": {"env": "NUM_EPISODES", "type": "integer", "min": 1, "max": 1000, "default": 16,
                                  "flag": "--num-episodes"}},
    "inputs": {"checkpoint": {"kinds": ["rl-checkpoint"], "format": "bucket-prefix", "env_bucket": "DATA_BUCKET",
                              "env_prefix": "CHECKPOINT_PREFIX", "required": True, "flag": "--checkpoint",
                              "require": [{"attribute": "framework", "equals": "rsl_rl"},
                                          {"attribute": "task", "matches": "^Isaac-Velocity-(Flat|Rough)-G1-v[0-9]+$",
                                           "severity": "warning"}]}},
    "constants": {"REGION": "{aws.region}"},
    "rules": [{"rule": "same-bucket", "input": "checkpoint",
               "message": "The evaluation reads its checkpoint from and writes its report to one bucket."}],
    "policy": _policy(),
    "presets": {"eval": {"settings": {}, "max_runtime": "1h", "expected": {"duration": "10m", "source": "inferred"}}},
    "default_preset": "eval", "portal_preset": "eval", "limits": {"max_runtime": "2h", "startup_allowance": "20m"},
    "outputs": {"env": {"RESULTS_PREFIX": "{outputs.prefix}/results"},
                "artifacts": [{"name": "report", "glob": "results/**", "kind": "arena-results"}]},
    "produces": [{"kind": "arena-results"}], "next": [],
}

GR00T = {
    "id": "gr00t-n17-finetune", "version": 1, "family": "gr00t", "category": "training", "enabled_by_default": True,
    "image": {"key": "gr00t-training-n17", "contract": "v1", "requires_contract": False, "requires_features": []},
    "entrypoint": {"cmd": ["batch-train"]},
    "resources": {"gpus": 1, "vcpus": 16, "memory_mib": 122880},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "gr00t", "retry_on_host_failure": True},
                 "eks": {"pool": "gpu", "cpu": 14, "memory_gib": 110}},
    "settings": {
        "batch_size": {"env": "BATCH_SIZE", "type": "integer", "min": 1, "max": 512, "default": 2, "flag": "--batch-size"},
        "embodiment": {"env": "EMBODIMENT_CONFIG", "type": "enum", "choices": ["g1_dex3", "ur3"], "default": "g1_dex3",
                       "flag": "--embodiment"},
        "max_steps": {"env": "MAX_STEPS", "type": "integer", "min": 1, "max": 200000, "default": 5000,
                      "flag": "--max-steps"},
        "tune_visual": {"env": "TUNE_VISUAL", "type": "boolean", "format": "01", "default": False, "advanced": True,
                        "flag": "--tune-visual"},
    },
    "order": {"settings": ["max_steps", "batch_size", "embodiment", "tune_visual"], "inputs": ["dataset"],
              "presets": ["smoke", "full"]},
    "inputs": {"dataset": {"kinds": ["lerobot-dataset"], "format": "s3-prefix", "env": "DATASET_S3_URI",
                           "scopes": ["datasets"], "required": True, "default": "{adoption.gr00t_n17_dataset}",
                           "flag": "--dataset"}},
    "constants": {"BASE_MODEL": "nvidia/GR00T-N1.7-3B"},
    "rules": [{"rule": "divisible", "setting": "batch_size", "by": "gpus",
               "message": "--batch-size must be divisible by the GPU count."},
              {"rule": "requires-gpus", "setting": "tune_visual", "equals": True, "min": 4,
               "message": "--tune-visual needs 4 GPUs - use gr00t-n17-finetune-4gpu."}],
    "policy": _policy(),
    "presets": {"full": {"settings": {"max_steps": 5000}, "max_runtime": "14h",
                         "expected": {"duration": "12h", "source": "inferred"}},
                "smoke": {"settings": {"max_steps": 15}, "max_runtime": "1h",
                          "expected": {"duration": "8m", "source": "documented"}}},
    "default_preset": "smoke", "portal_preset": "smoke", "limits": {"max_runtime": "24h", "startup_allowance": "30m"},
    "outputs": {"env": {"CHECKPOINT_BUCKET": "{outputs.bucket}", "CHECKPOINT_PREFIX": "{outputs.prefix}"},
                "artifacts": [{"name": "final", "glob": "*.safetensors", "kind": "gr00t-checkpoint"},
                              {"name": "checkpoints", "glob": "checkpoint-*/**"}],
                "metrics": {"file": "training_metadata.json", "format": "json"}},
    "produces": [{"kind": "gr00t-checkpoint", "attributes": {"model": "n17", "embodiment": "{settings.embodiment}"}}],
    "next": [],
}

COSMOS = {
    "id": "cosmos3-nano-generate", "version": 1, "family": "cosmos", "category": "generation",
    "enabled_by_default": False,
    "image": {"key": "cosmos3-job", "contract": "v1", "requires_contract": False, "requires_features": []},
    "entrypoint": {"cmd": []},
    "resources": {"gpus": 1},
    "backends": {"preferred": ["eks"], "eks": {"pool": "gpu", "cpu": 14, "memory_gib": 100}},
    "settings": {"prompt": {"env": "PROMPT", "type": "string", "max_length": 2000, "required": True, "flag": "--prompt"}},
    "inputs": {}, "constants": {}, "rules": [], "policy": _policy(),
    "presets": {"default": {"settings": {}, "max_runtime": "45m", "expected": {"duration": "30m", "source": "documented"}}},
    "default_preset": "default", "portal_preset": "default", "limits": {"max_runtime": "1h", "startup_allowance": "40m"},
    "outputs": {"env": {"OUTPUT_S3_PREFIX": "{outputs.uri}"}, "artifacts": [{"name": "video", "glob": "*.mp4", "kind": "video"}]},
    "produces": [{"kind": "video"}], "next": [],
}

DOCS = {
    "gpu-check": {"title": "GPU check (1 GPU)", "summary": "Proves the whole path and prints the GPU it got.",
                  "maturity": "preview"},
    "isaac-lab-ppo": {"title": "Isaac Lab PPO, 1 GPU", "summary": "Trains a locomotion policy with Isaac Lab.",
                      "maturity": "preview",
                      "help": {"settings": {"task": "Isaac Lab task id.", "num_envs": "Parallel environments.",
                                            "max_iterations": "PPO iterations."}, "inputs": {}}},
    "arena-g1-velocity-eval": {"title": "Arena G1 velocity evaluation", "summary": "Scores a G1 velocity policy.",
                               "maturity": "preview",
                               "help": {"settings": {}, "inputs": {"checkpoint": "A succeeded run of isaac-lab-ppo."}}},
    "gr00t-n17-finetune": {"title": "GR00T N1.7 fine-tune, 1 GPU", "summary": "Fine-tunes NVIDIA GR00T N1.7.",
                           "maturity": "preview"},
    "cosmos3-nano-generate": {"title": "Cosmos 3 Nano generation", "summary": "Generates one clip from a prompt.",
                              "maturity": "needs-change"},
}


def make_lock(**changes) -> dict:
    compiled = {"gpu-check": GPU_CHECK, "isaac-lab-ppo": ISAAC, "arena-g1-velocity-eval": ARENA,
                "gr00t-n17-finetune": GR00T, "cosmos3-nano-generate": COSMOS}
    entries = {eid: _item(copy.deepcopy(c), copy.deepcopy(DOCS[eid])) for eid, c in sorted(compiled.items())}
    lock = {"schema": "pai.edh/job-catalog-lock-v1", "generated_by": "pai 0.1.0", "min_cli_version": "0.1.0",
            "catalog_digest": "sha256:" + "c" * 64, "sources": [], "base": None, "images": {},
            "scopes": {"datasets": {"bucket": "{foundation.datasets_bucket}", "prefix": "groot-data/"}},
            "kinds": {"rl-checkpoint": {"attributes": ["framework", "task"]}, "gr00t-checkpoint": {},
                      "lerobot-dataset": {}, "arena-results": {}, "video": {}},
            "entries": entries, "pipelines": {"g1-velocity-train-eval": {"version": 1, "compiled": {}}}}
    lock.update(changes)
    return lock


LOCK = make_lock()
MARKERS = {eid: f"v1/1/{item['digest'][7:19]}" for eid, item in LOCK["entries"].items()}


# =============================================================================================================
# What EDH lists: definitions rendered like edh-on-aws/infra renders catalog entries, and their queues
# =============================================================================================================

def contract_json(entry_id: str) -> str:
    return json.dumps({"v": 1, "entry": entry_id, "records": f"s3://{RECORDS}/v1",
                       "outputs": {"bucket": OUTPUTS, "base": f"edh-runs/{entry_id}"}, "max_runtime_s": 28800,
                       "default_runtime_s": 1800, "startup_s": 900}, separators=(",", ":"))


def definition(entry_id: str, *, revision: int = 4, queue: str = "pai-dev-isaac-lab", contract: bool = True,
               marker: str | None = None, instance_type: str = "g6e.4xlarge", image: str = IMAGE,
               extra_env: tuple = (), timeout: int = 1800) -> dict:
    env = [{"name": "TASK", "value": "Isaac-Velocity-Flat-G1-v0"}] if entry_id == "isaac-lab-ppo" else []
    env += list(extra_env)
    env += [{"name": "PAI_EDH_PROFILE", "value": entry_id}, {"name": "PAI_BACKEND", "value": "batch"},
            {"name": "PAI_CATALOG", "value": marker or MARKERS[entry_id]}]
    if contract:
        env.append({"name": "PAI_RUN_CONTRACT", "value": contract_json(entry_id)})
    name = f"pai-dev-{entry_id}"
    return {
        "jobDefinitionName": name, "revision": revision, "status": "ACTIVE", "type": "container",
        "jobDefinitionArn": f"arn:aws:batch:{REGION}:{ACCOUNT}:job-definition/{name}:{revision}",
        "retryStrategy": {"attempts": 2, "evaluateOnExit": [{"onStatusReason": "Host EC2*", "action": "retry"},
                                                            {"onReason": "*", "action": "exit"}]},
        "timeout": {"attemptDurationSeconds": timeout},
        "containerProperties": {"image": image, "command": ["batch-train"], "environment": env,
                                "logConfiguration": {"logDriver": "awslogs", "options": {
                                    "awslogs-group": "/aws/batch/pai-dev-front-door", "awslogs-region": REGION,
                                    "awslogs-stream-prefix": entry_id}}},
        "tags": {"Project": "physical-ai", "Environment": "dev", "Component": "edh-batch-front-door",
                 "pai:protected": "true", f"edh:visibility:{CLUSTER}": "true", "pai:workload": entry_id,
                 "pai:queue": queue, "pai:instance-type": instance_type},
        "propagateTags": True, "platformCapabilities": ["EC2"], "containerOrchestrationType": "ECS",
    }


def queue(name: str, state: str = "ENABLED") -> dict:
    return {"jobQueueName": name, "jobQueueArn": f"arn:aws:batch:{REGION}:{ACCOUNT}:job-queue/{name}", "state": state,
            "status": "VALID", "priority": 1, "jobQueueType": "ECS",
            "computeEnvironmentOrder": [{"order": 1, "computeEnvironment":
                                         f"arn:aws:batch:{REGION}:{ACCOUNT}:compute-environment/physical-ai-dev-rl"}],
            "tags": {"pai:protected": "true", f"edh:visibility:{CLUSTER}": "true"}}


def default_definitions() -> list:
    return [definition("gpu-check"), definition("isaac-lab-ppo"), definition("arena-g1-velocity-eval"),
            definition("gr00t-n17-finetune", queue="pai-dev-gr00t", image=GR00T_IMAGE,
                       extra_env=({"name": "DATASET_S3_URI", "value": f"s3://{DATASETS}/groot-data/pick_place/"},))]


def ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def job(job_id: str, run_id: str | None, entry_id: str, status: str, *, created: datetime = NOW,
        started: datetime | None = None, stopped: datetime | None = None, exit_code=None, reason: str | None = None,
        env: dict | None = None, owner: str = USER) -> dict:
    environment = [{"name": "PAI_EDH_PROFILE", "value": entry_id}, {"name": "PAI_CATALOG", "value": MARKERS[entry_id]},
                   {"name": "PAI_RUN_CONTRACT", "value": contract_json(entry_id)}]
    if run_id:
        environment.append({"name": "PAI_RUN_ID", "value": run_id})
    environment += [{"name": k, "value": v} for k, v in (env or {}).items()]
    item = {"jobArn": f"arn:aws:batch:{REGION}:{ACCOUNT}:job/{job_id}", "jobId": job_id,
            "jobName": run_id or f"portal-{job_id[:8]}", "jobQueueName": "pai-dev-isaac-lab",
            "jobQueue": f"arn:aws:batch:{REGION}:{ACCOUNT}:job-queue/pai-dev-isaac-lab", "status": status,
            "createdAt": ms(created), "attempts": [],
            "jobDefinition": f"arn:aws:batch:{REGION}:{ACCOUNT}:job-definition/pai-dev-{entry_id}:4",
            "container": {"image": IMAGE, "environment": environment, "logStreamName": f"{entry_id}/default/abc123",
                          "logConfiguration": {"options": {"awslogs-group": "/aws/batch/pai-dev-front-door"}}},
            "tags": {"pai:protected": "true", "pai:workload": entry_id, "edh:JobOwner": owner, "edh:ClusterId": CLUSTER}}
    if started:
        item["startedAt"] = ms(started)
    if stopped:
        item["stoppedAt"] = ms(stopped)
    if exit_code is not None or reason:
        item["attempts"] = [{"container": {"exitCode": exit_code, "reason": None},
                             "statusReason": reason or "Essential container in task exited"}]
        item["container"]["exitCode"] = exit_code
    if reason:
        item["statusReason"] = reason
    return item


def listing(items: list) -> dict:
    return {"status": 200, "body": {"success": True, "message": items}}


class FakeTransport:
    """Serves EDH's Batch endpoints from lists and records every request; no sockets."""

    def __init__(self):
        self.definitions = default_definitions()
        self.queues = [queue("pai-dev-isaac-lab"), queue("pai-dev-gr00t")]
        self.named_queues: dict = {}
        self.jobs: list = []
        self.jobs_script: list | None = None
        self.submit_reply: object = None
        self.calls: list = []
        self.routes: dict = {}

    def send(self, method, target, headers, body, timeout, max_bytes=None):
        parts = urllib.parse.urlsplit(target)
        call = {"method": method, "path": parts.path, "params": dict(urllib.parse.parse_qsl(parts.query)),
                "form": dict(urllib.parse.parse_qsl(body.decode())) if body else {}, "headers": dict(headers)}
        self.calls.append(call)
        response = self.answer(call)
        if isinstance(response, BaseException):
            raise response
        return response["status"], {"Content-Type": "application/json"}, json.dumps(response["body"]).encode()

    def answer(self, call):
        route = self.routes.get((call["method"], call["path"]))
        if route is not None:
            return route(call) if callable(route) else route
        path, method, params = call["path"], call["method"], call["params"]
        if (method, path) == ("GET", f"{API}/job_definition"):
            name = params.get("job_definition")
            return listing([d for d in self.definitions if not name or d["jobDefinitionName"] == name])
        if (method, path) == ("GET", f"{API}/job_queue"):
            name = params.get("job_queue")
            if name:
                return listing([q for q in [*self.queues, *self.named_queues.values()] if q["jobQueueName"] == name])
            return listing(self.queues)
        if (method, path) == ("GET", f"{API}/jobs"):
            if self.jobs_script:
                step = self.jobs_script.pop(0) if len(self.jobs_script) > 1 else self.jobs_script[0]
                return listing(step() if callable(step) else step)
            return listing(self.jobs)
        if (method, path) == ("POST", f"{API}/job"):
            if self.submit_reply is not None:
                return self.submit_reply
            name = call["form"].get("job_name")
            return {"status": 200, "body": {"success": True,
                                            "message": f"Job {name} submitted successfully. Job ID: {JOB_ID}"}}
        if (method, path) == ("DELETE", f"{API}/job"):
            return {"status": 200, "body": {"success": True, "message": "Job terminated successfully."}}
        return {"status": 404, "body": {"success": False, "message": "Not found"}}


class Harness:
    def __init__(self, *, user: str = USER, lock: dict | None = None, runs: dict | None = None, batch: dict | None = None):
        self.settings = EdhSettings(cluster_id=CLUSTER, endpoint="https://edh.example.com", user=user, region=REGION,
                                    batch=batch)
        self.settings.runs = dict(runs if runs is not None else {"models_bucket": MODELS})
        self.transport = FakeTransport()
        store = TokenStore(self.settings, layers=("env",), environ={"PAI_EDH_TOKEN": TOKEN, "PAI_EDH_USER": user})
        self.client = EdhClient(self.settings, store=store, transport=self.transport, sleep=lambda _s: None)
        self.lock = lock if lock is not None else LOCK

    def obj(self) -> dict:
        return {"settings": self.settings, "client": self.client, "catalog_lock": copy.deepcopy(self.lock)}

    def run(self, *args, input=None):
        return CliRunner().invoke(cmd_run.run_group, list(args), input=input, obj=self.obj())

    def catalog(self, *args):
        return CliRunner().invoke(cmd_run.catalog_group, list(args), obj=self.obj())

    def runs(self, *args, input=None):
        return CliRunner().invoke(cmd_runs.runs_group, list(args), input=input, obj=self.obj())

    def calls(self, method: str, suffix: str) -> list:
        return [c for c in self.transport.calls if c["method"] == method and c["path"] == f"{API}/{suffix}"]

    def posts(self) -> list:
        return self.calls("POST", "job")


def doc(result) -> dict:
    return json.loads(result.stdout)


def lines(result) -> list:
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def envvars(form: dict) -> list:
    return json.loads(form["envVars"])


def env_names(form: dict) -> list:
    return [e["name"] for e in envvars(form)]


def env_map(form: dict) -> dict:
    return {e["name"]: e["value"] for e in envvars(form)}


# =============================================================================================================
# Fake AWS (the caller's own credentials: prices, run records, logs, artifacts)
# =============================================================================================================

def client_error(code: str, operation: str = "Op"):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class _Body:
    def __init__(self, data: bytes):
        self.data = data

    def read(self, limit=None):
        return self.data if limit is None else self.data[:limit]


class FakeS3:
    def __init__(self, objects: dict | None = None, denied: set | None = None):
        self.objects = dict(objects or {})   # {(bucket, key): bytes}
        self.denied = set(denied or ())      # buckets that refuse reads
        self.copies: list = []
        self.puts: list = []
        self.downloads: list = []

    def _check(self, bucket):
        if bucket in self.denied:
            raise client_error("AccessDenied")

    def get_object(self, Bucket, Key):
        self._check(Bucket)
        if (Bucket, Key) not in self.objects:
            raise client_error("NoSuchKey", "GetObject")
        return {"Body": _Body(self.objects[(Bucket, Key)])}

    def head_object(self, Bucket, Key):
        self._check(Bucket)
        if (Bucket, Key) not in self.objects:
            raise client_error("404", "HeadObject")
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def list_objects_v2(self, Bucket, Prefix="", MaxKeys=1000, ContinuationToken=None):
        self._check(Bucket)
        keys = sorted(k for b, k in self.objects if b == Bucket and k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start:start + MaxKeys]
        more = start + MaxKeys < len(keys)
        reply = {"Contents": [{"Key": k, "Size": len(self.objects[(Bucket, k)]), "LastModified": NOW} for k in page],
                 "IsTruncated": more}
        if more:
            reply["NextContinuationToken"] = str(start + MaxKeys)
        return reply

    def copy(self, source, bucket, key):
        self._check(source["Bucket"])
        self.copies.append((source["Bucket"], source["Key"], bucket, key))
        self.objects[(bucket, key)] = self.objects[(source["Bucket"], source["Key"])]

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.puts.append((Bucket, Key))
        self.objects[(Bucket, Key)] = Body if isinstance(Body, bytes) else str(Body).encode()

    def download_file(self, bucket, key, path):
        self.downloads.append((bucket, key, path))
        with open(path, "wb") as handle:
            handle.write(self.objects[(bucket, key)])


class FakeLogs:
    def __init__(self, events: list | None = None):
        self.events = list(events or [])
        self.calls: list = []

    def get_log_events(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("nextToken"):
            return {"events": [], "nextForwardToken": kwargs["nextToken"]}
        events = self.events if kwargs.get("startFromHead", True) else self.events[-kwargs.get("limit", 10000):]
        return {"events": [{"timestamp": ms(NOW), "message": m} for m in events], "nextForwardToken": "f/1"}


class FakeSession:
    def __init__(self, s3: FakeS3 | None = None, logs: FakeLogs | None = None):
        self.s3, self.logs = s3 or FakeS3(), logs or FakeLogs()
        self.clients: list = []

    def client(self, name, region_name=None):
        self.clients.append(name)
        if name == "batch":
            raise AssertionError("the launch path must never create a boto3 Batch client")
        return {"s3": self.s3, "logs": self.logs}[name]


class Clock:
    """Fake time for --watch: sleeping advances the monotonic clock and the wall clock together."""

    def __init__(self, start: datetime = NOW):
        self.start, self.t = start, 0.0
        self.sleeps: list = []

    def monotonic(self):
        return self.t

    def now(self):
        return self.start + timedelta(seconds=self.t)

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


@pytest.fixture
def edh(monkeypatch):
    """A signed-in engineer without AWS credentials, a fixed clock and a known price."""
    monkeypatch.setattr(cmd_run, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(cmd_batch, "aws_session", lambda settings, region: None)
    monkeypatch.setattr(cmd_run, "_now", lambda: NOW)
    hexes = iter(["7f3a"] + [f"{n:04x}" for n in range(1, 500)])
    monkeypatch.setattr(cmd_run, "_random_hex", lambda: next(hexes))
    monkeypatch.setattr(cmd_run, "checkout_state", lambda: ("0123456789ab", False))
    monkeypatch.setattr(cmd_run, "price_quote", lambda instance_type, region, settings, client, reasons=None:
                        pricing.PriceQuote(3.00424, "aws-price-list", instance_type, region))
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: None)
    monkeypatch.setattr(cmd_run, "local_module", lambda: None)
    return Harness()


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(cmd_run, "_monotonic", fake.monotonic)
    monkeypatch.setattr(cmd_run, "_sleep", fake.sleep)
    monkeypatch.setattr(cmd_run, "_now", fake.now)
    return fake


RUN_ID = "isaac-lab-ppo-261218-091205-7f3a"


# =============================================================================================================
# The Batch form
# =============================================================================================================

def test_run_sends_the_exact_batch_form_and_nothing_else(edh):
    result = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 0, result.output
    [post] = edh.posts()
    form = post["form"]
    assert list(form) == ["job_name", "job_definition", "job_queue", "execution_timeout", "envVars"]
    assert form["job_name"] == RUN_ID
    assert form["job_definition"] == f"arn:aws:batch:{REGION}:{ACCOUNT}:job-definition/pai-dev-isaac-lab-ppo:4"
    assert form["job_queue"] == "pai-dev-isaac-lab"                  # the definition's pai:queue
    assert form["execution_timeout"] == "1800"                       # the smoke preset's max runtime, always sent
    assert env_names(form) == ["PAI_RUN_ID", "PAI_RUN_META", "PAI_EDH_TIMEOUT_SECONDS", "TASK", "NUM_ENVS",
                               "MAX_ITERATIONS", "FRAMEWORK"]       # every setting, in catalog order
    values = env_map(form)
    assert values["PAI_RUN_ID"] == RUN_ID and values["PAI_EDH_TIMEOUT_SECONDS"] == "1800"
    assert (values["NUM_ENVS"], values["MAX_ITERATIONS"], values["TASK"]) == ("256", "10", "Isaac-Velocity-Flat-G1-v0")
    meta = json.loads(values["PAI_RUN_META"])
    assert meta == {"v": 1, "cli": cmd_run.__version__, "git": "0123456789ab", "dirty": False, "preset": "smoke",
                    "parents": [], "pipeline": None, "step": None, "label": None, "by": USER,
                    "submitted": "2026-12-18T09:12:05Z"}
    assert not cmd_run.CATALOG_NEVER_SENT & set(form)
    assert TOKEN not in json.dumps(form)
    data = doc(result)["data"]
    assert data["run_id"] == RUN_ID and data["job_id"] == JOB_ID and data["definition"] == "pai-dev-isaac-lab-ppo:4"
    assert data["outputs"]["uri"] == f"s3://{OUTPUTS}/edh-runs/isaac-lab-ppo/{RUN_ID}/"
    assert data["outputs"]["expires_on"] == "2027-01-01"
    # Readiness first (definitions, queues), then the one POST; no other call.
    assert [(c["method"], c["path"].rsplit("/", 1)[-1]) for c in edh.transport.calls] == [
        ("GET", "job_definition"), ("GET", "job_queue"), ("POST", "job")]


def test_run_id_alone_on_stdout_and_the_summary_on_stderr(edh):
    result = edh.run("isaac-lab-ppo", "--yes")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == RUN_ID
    err = result.stderr
    assert "entry     isaac-lab-ppo v1 (preview) · preset smoke" in err
    assert "batch · pai-dev-isaac-lab-ppo:4 on pai-dev-isaac-lab (g6e.4xlarge)" in err
    assert "TASK=Isaac-Velocity-Flat-G1-v0 NUM_ENVS=256 MAX_ITERATIONS=10 FRAMEWORK=rsl_rl" in err
    assert "runtime   max 30m (+ up to 15m start-up)" in err
    assert ACCOUNT not in err, "messages name images without the registry host"


def test_cost_uses_the_expected_duration_and_the_cap(edh):
    data = doc(edh.run("isaac-lab-ppo", "--dry-run", "--json"))["data"]
    price = data["price"]
    # The reference price: (8m + 15m) x $3.00424/h ~ $1.15; 2 attempts x (30m + 15m) ~ $4.51.
    assert (price["hourly"], price["expected"], price["cap"], price["attempts"]) == (3.00424, 1.15, 4.51, 2)
    assert price["source"] == "aws-price-list" and price["instance_type"] == "g6e.4xlarge"
    human = edh.run("isaac-lab-ppo", "--dry-run")
    assert "cost      $3.00/h · expected ~$1.15 (inferred) · at most ~$4.51 (2 attempts × 45m)" in human.stderr


def test_settings_flags_presets_and_set_compose(edh):
    result = edh.run("isaac-lab-ppo", "--preset", "full", "--set", "num_envs=512", "--max-iterations", "40",
                     "--framework", "skrl", "--task", "Isaac-Velocity-Rough-G1-v0", "--yes", "--json")
    assert result.exit_code == 0, result.output
    values = env_map(edh.posts()[0]["form"])
    assert (values["NUM_ENVS"], values["MAX_ITERATIONS"], values["FRAMEWORK"], values["TASK"]) == (
        "512", "40", "skrl", "Isaac-Velocity-Rough-G1-v0")
    assert edh.posts()[0]["form"]["execution_timeout"] == "14400"     # the full preset's 4h
    assert json.loads(values["PAI_RUN_META"])["preset"] == "full"


@pytest.mark.parametrize("args, text", [
    (("--num-envs", "0"), "0 is not in the range 1<=x<=65536"),
    (("--framework", "ppo"), "'ppo' is not one of"),
    (("--task", "Velocity"), "does not match"),
    (("--set", "num_envs=lots"), "is not an integer"),
    (("--set", "nonsense=1"), "has no setting or input 'nonsense'"),
    (("--set", "num_envs"), "use KEY=VALUE"),
    (("--task", "Isaac-hf_" + "x" * 30 + "-v0"), "looks like a secret"),
    (("--max-runtime", "2h"), "add --allow-long"),
    (("--max-runtime", "9h", "--allow-long"), "above the 8h limit"),
    (("--max-runtime", "30s"), "at least 60 seconds"),
    (("--name", "Bad_Name"), "--name must use lowercase"),
    (("--label", "x" * 41), "at most 40 characters"),
    (("--plan-out", "plan.json"), "--plan-out needs --dry-run"),
    (("--preset", "huge"), "Invalid value for '--preset'"),
])
def test_refusals_exit_2_and_send_nothing(edh, args, text):
    result = edh.run("isaac-lab-ppo", *args, "--yes", "--json")
    assert result.exit_code == 2, result.output
    assert text in doc(result)["error"]["message"]
    assert not edh.posts()


def test_out_of_range_values_are_refused_before_any_edh_call(edh):
    result = edh.run("isaac-lab-ppo", "--num-envs", "70000", "--yes", "--json")
    assert result.exit_code == 2
    assert doc(result)["error"]["code"] == "usage"
    assert edh.transport.calls == [], "a typed value out of range never reaches EDH"
    text = edh.run("isaac-lab-ppo", "--num-envs", "70000", "--yes")
    assert text.exit_code == 2 and "1<=x<=65536" in text.stderr


def test_rules_are_checked_against_the_final_values(edh):
    edh.settings.runs = {"outputs_bucket": OUTPUTS}
    visual = edh.run("gr00t-n17-finetune", "--tune-visual", "--yes", "--json")
    assert visual.exit_code == 2 and "needs 4 GPUs" in doc(visual)["error"]["message"]
    assert not edh.posts()
    ok = edh.run("gr00t-n17-finetune", "--no-tune-visual", "--batch-size", "3", "--yes", "--json")
    assert ok.exit_code == 0, ok.output                                # 3 is divisible by 1 GPU
    values = env_map(edh.posts()[0]["form"])
    assert values["TUNE_VISUAL"] == "0" and values["BATCH_SIZE"] == "3"
    assert env_names(edh.posts()[0]["form"])[3:] == ["MAX_STEPS", "BATCH_SIZE", "EMBODIMENT_CONFIG", "TUNE_VISUAL",
                                                     "DATASET_S3_URI"]


def test_the_deployed_definition_supplies_an_adoption_default(edh):
    result = edh.run("gr00t-n17-finetune", "--yes", "--json")
    assert result.exit_code == 0, result.output
    form = edh.posts()[0]["form"]
    assert env_map(form)["DATASET_S3_URI"] == f"s3://{DATASETS}/groot-data/pick_place/"
    assert form["job_queue"] == "pai-dev-gr00t"


def test_a_required_value_without_a_terminal_names_the_flag(edh):
    edh.transport.definitions = [d for d in edh.transport.definitions
                                 if d["jobDefinitionName"] != "pai-dev-gr00t-n17-finetune"]
    edh.transport.definitions.append(definition("gr00t-n17-finetune", queue="pai-dev-gr00t", image=GR00T_IMAGE))
    result = edh.run("gr00t-n17-finetune", "--yes", "--json")
    assert result.exit_code == 2 and "needs --dataset" in doc(result)["error"]["message"]
    assert not edh.posts()


def test_dataset_outside_the_read_scopes_is_refused(edh):
    outside = edh.run("gr00t-n17-finetune", "--dataset", f"s3://{DATASETS}/other/", "--yes", "--json")
    assert outside.exit_code == 2 and "outside the read scopes" in doc(outside)["error"]["message"]
    prefix = edh.run("gr00t-n17-finetune", "--dataset", f"s3://{DATASETS}/groot-data/x", "--yes", "--json")
    assert prefix.exit_code == 2 and "ends with '/'" in doc(prefix)["error"]["message"]
    inside = edh.run("gr00t-n17-finetune", "--dataset", f"s3://{DATASETS}/groot-data/mine/", "--yes", "--json")
    assert inside.exit_code == 0, inside.output
    assert any("deployment value this CLI cannot see" in w for w in doc(inside)["warnings"])


def test_run_ids_are_unique_and_names_are_checked(edh, monkeypatch):
    first = doc(edh.run("isaac-lab-ppo", "--yes", "--json"))["data"]["run_id"]
    assert re.fullmatch(r"isaac-lab-ppo-\d{6}-\d{6}-[0-9a-f]{4}", first) and len(first) <= 51
    hexes = iter(["7f3a", "7f3a", "0b1c"])
    monkeypatch.setattr(cmd_run, "_random_hex", lambda: next(hexes))
    second = doc(edh.run("isaac-lab-ppo", "--yes", "--json"))["data"]["run_id"]
    assert second == "isaac-lab-ppo-261218-091205-0b1c", "a clash with a local record draws again"
    own = edh.run("isaac-lab-ppo", "--name", "my-ppo-1", "--yes", "--json")
    assert own.exit_code == 0 and edh.posts()[-1]["form"]["job_name"] == "my-ppo-1"
    taken = edh.run("isaac-lab-ppo", "--name", "my-ppo-1", "--yes", "--json")
    assert taken.exit_code == 8 and "already used" in doc(taken)["error"]["message"]


def test_the_local_record_is_owner_only_and_holds_the_exact_form(edh):
    assert edh.run("isaac-lab-ppo", "--label", "first try", "--yes", "--json").exit_code == 0
    path = cmd_run.record_path(RUN_ID)
    record = json.loads(path.read_text())
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert record["schema"] == "pai.edh.run/v1" and record["state"] == "submitted"
    assert record["request"] == edh.posts()[0]["form"]
    assert record["edh"]["job_id"] == JOB_ID and record["label"] == "first try"
    assert record["settings"] == {"task": "Isaac-Velocity-Flat-G1-v0", "num_envs": "256", "max_iterations": "10",
                                  "framework": "rsl_rl"}
    assert record["owner"] == {"user": USER, "verified": False, "source": "claimed"}
    assert TOKEN not in path.read_text()
    # The CLI's record follows the published run-record schema (edh-on-aws/catalog/schema/run.v1.schema.json).
    from pai.edh.catalog.schema import Registry
    from pai.edh.catalog.sources import schema_dir

    assert Registry.from_dir(schema_dir()).validate(record, "urn:pai:edh:run-v1") == []


def test_the_record_is_written_before_the_post(edh):
    seen = {}

    def submit(call):
        seen["record"] = cmd_run.read_record(call["form"]["job_name"])
        return {"status": 200, "body": {"success": True, "message": f"Job x submitted successfully. Job ID: {JOB_ID}"}}

    edh.transport.routes[("POST", f"{API}/job")] = submit
    assert edh.run("isaac-lab-ppo", "--yes").exit_code == 0
    assert seen["record"]["state"] == "submitting" and seen["record"]["request"]["job_name"] == RUN_ID


def test_confirmation_is_needed_without_yes(edh, monkeypatch):
    assert edh.run("isaac-lab-ppo").exit_code == 2 and not edh.posts()
    assert edh.run("isaac-lab-ppo", "--json").exit_code == 2 and not edh.posts()
    monkeypatch.setattr(cmd_batch, "_interactive", lambda: True)
    declined = edh.run("isaac-lab-ppo", input="n\n")
    assert declined.exit_code == 1 and not edh.posts()
    assert not cmd_run.record_path(RUN_ID).exists(), "a declined run leaves no record"
    assert edh.run("isaac-lab-ppo", input="y\n").exit_code == 0 and len(edh.posts()) == 1


def test_group_level_options_apply_to_the_entry(edh):
    result = edh.run("--yes", "--json", "isaac-lab-ppo")
    assert result.exit_code == 0, result.output
    assert doc(result)["command"] == "run.isaac-lab-ppo"


# =============================================================================================================
# Readiness and the backend choice
# =============================================================================================================

def test_entry_without_a_visible_definition_says_what_to_deploy(edh):
    edh.transport.definitions = [d for d in edh.transport.definitions if d["tags"]["pai:workload"] != "isaac-lab-ppo"]
    result = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 4
    error = doc(result)["error"]
    assert "has no visible definition" in error["message"]
    assert "pai edh admin catalog images --build --write-lock" in error["hint"]
    assert "terraform -chdir=edh-on-aws/infra apply" in error["hint"]
    assert not edh.posts()


def test_explicit_backend_that_is_not_ready_exits_4_with_its_fix(edh):
    eks = edh.run("isaac-lab-ppo", "--backend", "eks", "--yes", "--json")
    assert eks.exit_code == 4 and "not-deployed on eks" in doc(eks)["error"]["message"]
    assert "no EKS front-door support" in doc(eks)["error"]["message"]
    none = edh.run("cosmos3-nano-generate", "--backend", "batch", "--prompt", "a red cube", "--yes", "--json")
    assert none.exit_code == 4 and "has no batch backend" in doc(none)["error"]["message"]
    assert not edh.posts()


def test_disabled_queue_is_told_apart_with_one_named_lookup(edh):
    edh.transport.queues = [queue("pai-dev-gr00t")]
    edh.transport.named_queues = {"pai-dev-isaac-lab": queue("pai-dev-isaac-lab", state="DISABLED")}
    result = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 4 and "DISABLED" in doc(result)["error"]["message"]
    lookups = [c for c in edh.calls("GET", "job_queue") if c["params"].get("job_queue")]
    assert [c["params"]["job_queue"] for c in lookups] == ["pai-dev-isaac-lab"]
    edh.transport.named_queues = {}
    hidden = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert hidden.exit_code == 4 and "is not visible to this EDH cluster" in doc(hidden)["error"]["message"]


def test_feature_flag_denial_exits_3(edh):
    edh.transport.routes[("GET", f"{API}/job_definition")] = {"status": 400, "body": {
        "success": False, "message": "Feature not available for you on this EDH cluster."}}
    result = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 3, result.output
    assert "AllowedUsers" in doc(result)["error"]["hint"] and not edh.posts()


def test_drift_is_shown_and_require_current_refuses(edh):
    edh.transport.definitions[1] = definition("isaac-lab-ppo", marker="v1/0/000000000000")
    drift = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert drift.exit_code == 0, drift.output
    assert "note      ready (drift)" in edh.run("isaac-lab-ppo", "--yes").stderr
    strict = edh.run("isaac-lab-ppo", "--require-current", "--yes", "--json")
    assert strict.exit_code == 8 and "v1/0/000000000000" in doc(strict)["error"]["message"]
    assert len(edh.posts()) == 2


def test_legacy_definition_gets_the_rendered_output_variables(edh):
    edh.settings.runs = {"outputs_bucket": OUTPUTS}
    edh.transport.definitions[1] = definition("isaac-lab-ppo", contract=False)
    result = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert any("has no run contract" in w for w in doc(result)["warnings"])
    values = env_map(edh.posts()[0]["form"])
    assert values["CHECKPOINT_BUCKET"] == OUTPUTS
    assert values["CHECKPOINT_PREFIX"] == f"edh-runs/isaac-lab-ppo/{RUN_ID}"
    assert env_names(edh.posts()[0]["form"])[-2:] == ["CHECKPOINT_BUCKET", "CHECKPOINT_PREFIX"]


def test_an_entry_that_needs_the_run_contract_is_not_run_in_legacy_mode(edh):
    edh.transport.definitions[2] = definition("arena-g1-velocity-eval", contract=False)
    result = edh.run("arena-g1-velocity-eval", "--checkpoint", f"s3://{OUTPUTS}/edh-runs/isaac-lab-ppo/x/",
                     "--yes", "--json")
    assert result.exit_code == 4 and "needs the run contract" in doc(result)["error"]["message"]


def test_definition_problems_make_an_entry_not_deployed(edh):
    unpinned = definition("isaac-lab-ppo", image="registry.example.com/physical-ai/isaac-lab:3.0.0")
    edh.transport.definitions[1] = unpinned
    result = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 4 and "not pinned by digest" in doc(result)["error"]["message"]


def test_several_definitions_are_disambiguated_by_the_name_prefix(edh):
    other = definition("isaac-lab-ppo")
    other["jobDefinitionName"] = "pai-prod-isaac-lab-ppo"
    other["jobDefinitionArn"] = f"arn:aws:batch:{REGION}:{ACCOUNT}:job-definition/pai-prod-isaac-lab-ppo:9"
    edh.transport.definitions.append(other)
    ambiguous = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert ambiguous.exit_code == 4 and "several definitions serve" in doc(ambiguous)["error"]["message"]
    chosen = Harness(batch={"name_prefix": "pai-dev-"})
    chosen.transport.definitions = edh.transport.definitions
    result = chosen.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert chosen.posts()[0]["form"]["job_definition"].endswith("pai-dev-isaac-lab-ppo:4")


# =============================================================================================================
# Dry runs and plans
# =============================================================================================================

def test_dry_run_makes_reads_only_and_works_without_aws_credentials(edh, monkeypatch, tmp_path):
    monkeypatch.setattr(cmd_run, "price_quote", lambda *args, **kwargs: None)
    result = edh.run("isaac-lab-ppo", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    assert {c["method"] for c in edh.transport.calls} == {"GET"}
    data = doc(result)["data"]
    assert data["schema"] == "pai.edh/run-plan-v1" and data["request"]["job_name"] == RUN_ID
    assert data["price"]["hourly"] is None and any("no price estimate" in w for w in doc(result)["warnings"])
    assert not cmd_run.runs_dir().exists() or not list(cmd_run.runs_dir().iterdir()), "a dry run writes nothing"
    assert not cmd_run._cache_path(edh.settings).exists(), "not even the readiness cache"
    human = edh.run("isaac-lab-ppo", "--dry-run", "--name", "my-dry-run")
    printed = json.loads(human.stdout)
    assert printed["path"] == "/api/containers/batch/job" and printed["form"]["job_name"] == "my-dry-run"


def test_plan_out_and_from_plan_post_the_same_bytes(edh, tmp_path):
    plan = tmp_path / "plan.json"
    planned = edh.run("isaac-lab-ppo", "--preset", "full", "--dry-run", "--plan-out", str(plan), "--json")
    assert planned.exit_code == 0, planned.output
    if os.name != "nt":
        assert stat.S_IMODE(plan.stat().st_mode) == 0o600
    assert not edh.posts()
    saved = json.loads(plan.read_text())["request"]
    submitted = edh.run("--from-plan", str(plan), "--yes", "--json")
    assert submitted.exit_code == 0, submitted.output
    sent = edh.posts()[0]
    assert sent["form"] == saved
    assert urllib.parse.urlencode(saved) == urllib.parse.urlencode(sent["form"])
    again = edh.run("--from-plan", str(plan), "--yes", "--json")
    assert again.exit_code == 8 and "--again" in doc(again)["error"]["message"]
    once_more = edh.run("--from-plan", str(plan), "--again", "--yes", "--json")
    assert once_more.exit_code == 0, once_more.output
    renamed = edh.posts()[1]["form"]
    assert renamed["job_name"] != saved["job_name"] and env_map(renamed)["PAI_RUN_ID"] == renamed["job_name"]
    assert {k: v for k, v in env_map(renamed).items() if k not in ("PAI_RUN_ID", "PAI_RUN_META")} == {
        k: v for k, v in env_map(saved).items() if k not in ("PAI_RUN_ID", "PAI_RUN_META")}


def test_a_changed_plan_is_refused(edh, tmp_path):
    plan = tmp_path / "plan.json"
    assert edh.run("isaac-lab-ppo", "--dry-run", "--plan-out", str(plan), "--json").exit_code == 0
    document = json.loads(plan.read_text())
    tampered = copy.deepcopy(document)
    env = json.loads(tampered["request"]["envVars"])
    env.append({"name": "NOTE", "value": "hf_" + "x" * 30})
    tampered["request"]["envVars"] = json.dumps(env)
    plan.write_text(json.dumps(tampered))
    secret = edh.run("--from-plan", str(plan), "--yes", "--json")
    assert secret.exit_code == 2 and "changed after --dry-run" in doc(secret)["error"]["message"]
    renamed = copy.deepcopy(document)
    renamed["request"]["job_name"] = "someone-elses-run"
    plan.write_text(json.dumps(renamed))
    assert edh.run("--from-plan", str(plan), "--yes", "--json").exit_code == 2
    moved = copy.deepcopy(document)
    moved["request"]["job_definition"] = moved["request"]["job_definition"].replace("isaac-lab-ppo", "gpu-check")
    plan.write_text(json.dumps(moved))
    assert edh.run("--from-plan", str(plan), "--yes", "--json").exit_code == 2
    assert not edh.posts()


def test_a_plan_on_an_inactive_revision_exits_8(edh, tmp_path):
    plan = tmp_path / "plan.json"
    assert edh.run("isaac-lab-ppo", "--dry-run", "--plan-out", str(plan), "--json").exit_code == 0
    edh.transport.definitions[1] = definition("isaac-lab-ppo", revision=5)
    stale = edh.run("--from-plan", str(plan), "--yes", "--json")
    assert stale.exit_code == 8 and "revision 4 of pai-dev-isaac-lab-ppo is INACTIVE (replaced by 5)" in \
        doc(stale)["error"]["message"]
    assert not edh.posts()


# =============================================================================================================
# Submit: lost replies, refusals, no Batch client
# =============================================================================================================

def test_a_lost_reply_is_found_by_the_run_id_instead_of_resubmitting(edh):
    edh.transport.routes[("POST", f"{API}/job")] = EdhTransportError(None, "connection reset")
    edh.transport.jobs = [job(JOB_ID, RUN_ID, "isaac-lab-ppo", "SUBMITTED")]
    result = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert doc(result)["data"]["job_id"] == JOB_ID and len(edh.posts()) == 1
    assert any("reply was lost" in w for w in doc(result)["warnings"])
    edh.transport.jobs = []
    lost = edh.run("isaac-lab-ppo", "--name", "never-arrived", "--yes", "--json")
    assert lost.exit_code == 7 and "pai edh runs list" in doc(lost)["error"]["hint"]
    assert cmd_run.read_record("never-arrived")["state"] == "submitting", "the record shows what is unknown"


def test_submit_refused_by_aws_batch_names_the_one_time_setup(edh):
    edh.transport.submit_reply = {"status": 500, "body": {
        "success": False, "message": "Unable to submit job: Unable to submit AWS Batch job."}}
    result = edh.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 5 and "step OP-I2" in doc(result)["error"]["hint"]
    assert len(edh.posts()) == 1, "a write is never retried"


def test_the_launch_path_creates_no_batch_client(edh, monkeypatch):
    session = FakeSession()
    monkeypatch.setattr(cmd_run, "aws_session", lambda settings, region: session)
    assert edh.run("isaac-lab-ppo", "--yes", "--json").exit_code == 0
    assert "batch" not in session.clients
    out = __import__("subprocess").run([sys.executable, "-c", "import sys, pai.edh.cmd_run, pai.edh.cmd_runs; "
                                        "print('boto3' in sys.modules)"], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False", "importing the modules does not import boto3"


def test_secrets_never_reach_the_form_or_the_output(edh):
    result = edh.run("isaac-lab-ppo", "--task", "Isaac-" + TOKEN[:30] + "-v0", "--yes", "--json")
    assert result.exit_code == 2
    assert TOKEN[:30] not in result.output and not edh.posts()


def test_not_logged_in_exits_3_without_a_call(monkeypatch):
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: None)
    monkeypatch.setattr(cmd_run, "local_module", lambda: None)
    harness = Harness()
    harness.client = EdhClient(harness.settings, store=TokenStore(harness.settings, layers=("env",), environ={}),
                               transport=harness.transport)
    result = harness.run("isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 3 and "pai edh login" in doc(result)["error"]["hint"]
    assert not harness.transport.calls


# =============================================================================================================
# Inputs bound to runs, dependencies
# =============================================================================================================

def _producer_record(edh, run_id: str, *, state: str = "submitted", job_id: str = JOB_ID, settings: dict | None = None,
                     created: datetime = NOW):
    cmd_run.write_record({
        "schema": "pai.edh.run/v1", "run_id": run_id, "entry": {"id": "isaac-lab-ppo", "version": 1},
        "preset": "smoke", "settings": settings or {"task": "Isaac-Velocity-Flat-G1-v0", "framework": "rsl_rl",
                                                    "num_envs": "256", "max_iterations": "10"},
        "inputs": {}, "backend": {"kind": "batch"}, "edh": {"job_id": job_id}, "source": {"tool": "cli"},
        "owner": {"user": USER}, "created_at": cmd_run.iso(created), "state": state,
        "outputs": {"uri": f"s3://{OUTPUTS}/edh-runs/isaac-lab-ppo/{run_id}/"}})


def test_a_succeeded_producer_run_binds_its_outputs_prefix(edh):
    producer = "isaac-lab-ppo-261217-080000-aaaa"
    _producer_record(edh, producer, job_id=OTHER_JOB)
    edh.transport.jobs = [job(OTHER_JOB, producer, "isaac-lab-ppo", "SUCCEEDED", created=NOW - timedelta(hours=25))]
    result = edh.run("arena-g1-velocity-eval", "--checkpoint", producer, "--yes", "--json")
    assert result.exit_code == 0, result.output
    form = edh.posts()[0]["form"]
    values = env_map(form)
    assert values["DATA_BUCKET"] == OUTPUTS and values["CHECKPOINT_PREFIX"] == f"edh-runs/isaac-lab-ppo/{producer}/"
    assert "job_dependencies" not in form
    assert json.loads(values["PAI_RUN_META"])["parents"] == [producer]
    record = cmd_run.read_record(doc(result)["data"]["run_id"])
    assert record["inputs"]["checkpoint"]["from_run"] == producer


def test_last_entry_reference_and_an_unfinished_producer_becomes_a_dependency(edh):
    running = "isaac-lab-ppo-261218-080000-bbbb"
    _producer_record(edh, running)
    edh.transport.jobs = [job(JOB_ID, running, "isaac-lab-ppo", "RUNNING")]
    result = edh.run("arena-g1-velocity-eval", "--checkpoint", running, "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert edh.posts()[0]["form"]["job_dependencies"] == JOB_ID
    last = edh.run("arena-g1-velocity-eval", "--checkpoint", "@last:isaac-lab-ppo", "--yes", "--json")
    assert last.exit_code == 4 and "no succeeded run of isaac-lab-ppo" in doc(last)["error"]["message"]


def test_a_failed_producer_or_a_wrong_kind_is_refused(edh):
    failed = "isaac-lab-ppo-261218-070000-cccc"
    _producer_record(edh, failed)
    edh.transport.jobs = [job(JOB_ID, failed, "isaac-lab-ppo", "FAILED", exit_code=1)]
    result = edh.run("arena-g1-velocity-eval", "--checkpoint", failed, "--yes", "--json")
    assert result.exit_code == 2 and "partial/" in doc(result)["error"]["message"]
    gr00t = edh.run("arena-g1-velocity-eval", "--checkpoint", f"s3://{OUTPUTS}/edh-runs/gr00t-n17-finetune/x/",
                    "--yes", "--json")
    assert gr00t.exit_code == 2 and "outside the read scopes" in doc(gr00t)["error"]["message"]
    other_bucket = edh.run("arena-g1-velocity-eval", "--checkpoint", "s3://elsewhere/edh-runs/isaac-lab-ppo/x/",
                           "--yes", "--json")
    assert other_bucket.exit_code == 2
    assert not edh.posts()


def test_a_local_producer_run_never_feeds_a_cloud_run(edh, tmp_path):
    local = "isaac-lab-ppo-261218-060000-0f0f"
    folder = tmp_path / "pai-runs" / local
    folder.mkdir(parents=True)
    (folder / "status.json").write_text(json.dumps({"state": "succeeded", "exit_code": 0}))
    cmd_run.write_record({"schema": "pai.edh.run/v1", "run_id": local, "entry": {"id": "isaac-lab-ppo", "version": 1},
                          "settings": {"framework": "rsl_rl", "task": "Isaac-Velocity-Flat-G1-v0"},
                          "backend": {"kind": "local"}, "edh": {}, "source": {"tool": "local"},
                          "created_at": cmd_run.iso(NOW), "outputs": {"local_dir": str(folder)}})
    direct = edh.run("arena-g1-velocity-eval", "--checkpoint", local, "--yes", "--json")
    assert direct.exit_code == 2 and "ran on this machine" in doc(direct)["error"]["message"]
    last = edh.run("arena-g1-velocity-eval", "--checkpoint", "@last:isaac-lab-ppo", "--yes", "--json")
    assert last.exit_code == 4, "@last:<entry> for a cloud run skips local runs"
    assert not edh.posts()


def test_producer_attributes_are_checked(edh):
    skrl = "isaac-lab-ppo-261217-060000-dddd"
    _producer_record(edh, skrl, job_id=OTHER_JOB, settings={"framework": "skrl", "task": "Isaac-Velocity-Flat-G1-v0"})
    edh.transport.jobs = [job(OTHER_JOB, skrl, "isaac-lab-ppo", "SUCCEEDED")]
    result = edh.run("arena-g1-velocity-eval", "--checkpoint", skrl, "--yes", "--json")
    assert result.exit_code == 2
    assert "with framework rsl_rl; run isaac-lab-ppo-261217-060000-dddd trained framework skrl" in \
        doc(result)["error"]["message"]


def test_after_waits_for_a_batch_run(edh):
    first = "isaac-lab-ppo-261218-085959-eeee"
    _producer_record(edh, first)
    edh.transport.jobs = [job(JOB_ID, first, "isaac-lab-ppo", "RUNNABLE")]
    result = edh.run("gpu-check", "--after", first, "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert edh.posts()[0]["form"]["job_dependencies"] == JOB_ID


# =============================================================================================================
# --watch
# =============================================================================================================

def _scripted(*states):
    """EDH listings that move the run through these states, one per listing."""
    steps = []
    for status, extra in states:
        def step(status=status, extra=extra):
            return [job(JOB_ID, RUN_ID, "isaac-lab-ppo", status, **extra)]
        steps.append(step)
    return steps


def test_watch_follows_the_run_and_exits_0(edh, clock):
    started, stopped = NOW + timedelta(minutes=3), NOW + timedelta(minutes=5, seconds=12)
    edh.transport.jobs_script = _scripted(("RUNNABLE", {}), ("STARTING", {}),
                                          ("RUNNING", {"started": started}),
                                          ("SUCCEEDED", {"started": started, "stopped": stopped, "exit_code": 0}))
    result = edh.run("isaac-lab-ppo", "--watch", "--yes")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == RUN_ID
    err = result.stderr
    assert "RUNNABLE   waiting for capacity" in err and "STARTING   pulling the image" in err
    assert "waited 1m for capacity" in err and "pulled in 1m" in err
    assert re.search(r"SUCCEEDED  exit 0 +ran 2m12s · ~\$", err)
    assert f"outputs  s3://{OUTPUTS}/edh-runs/isaac-lab-ppo/{RUN_ID}/  (expires 2027-01-01)" in err
    assert f"next     pai edh run arena-g1-velocity-eval --checkpoint {RUN_ID} --watch" in err
    listings = edh.calls("GET", "jobs")
    assert len(listings) == 4
    assert [c["params"]["time_range"] for c in listings] == ["1", "2", "2", "2"], "the window covers the run's age"
    assert sum(clock.sleeps) >= 3 * cmd_run.LIST_SECONDS, "EDH's listing is read at most once a minute"
    assert not edh.calls("DELETE", "job")
    assert cmd_run.read_record(RUN_ID)["state"] == "succeeded"


def test_watch_json_lines_end_with_the_final_envelope(edh, clock):
    edh.transport.jobs_script = _scripted(("RUNNING", {"started": NOW}),
                                          ("SUCCEEDED", {"started": NOW, "stopped": NOW + timedelta(minutes=2),
                                                         "exit_code": 0}))
    result = edh.run("isaac-lab-ppo", "--watch", "--yes", "--json")
    assert result.exit_code == 0, result.output
    events = lines(result)
    assert all(e["schema"] == "pai.edh/v1" for e in events)
    assert events[0]["data"]["type"] == "submitted" and events[0]["data"]["run_id"] == RUN_ID
    states = [e["data"].get("state") for e in events if e["data"].get("type") == "status"]
    assert states == ["RUNNING", "succeeded"]
    final = events[-1]
    assert final["ok"] is True and final["data"]["type"] == "final"
    assert final["data"]["final"]["state"] == "succeeded" and final["data"]["job_id"] == JOB_ID


@pytest.mark.parametrize("extra, kind", [
    ({"exit_code": 1}, "exit-code"),
    ({"exit_code": 137}, "oom"),
    ({"exit_code": 124}, "timeout"),
    ({"exit_code": 64}, "run-id-conflict"),
    ({"exit_code": 1, "reason": "Host EC2 (instance i-example) terminated."}, "host-terminated"),
    ({"reason": "MISCONFIGURATION:JOB_RESOURCE_REQUIREMENT"}, "unschedulable"),
    ({"reason": "Dependent Job failed"}, "dependency-failed"),
])
def test_watch_exits_10_with_the_error_kind(edh, clock, extra, kind):
    edh.transport.jobs_script = _scripted(("FAILED", {"started": NOW, "stopped": NOW + timedelta(minutes=1), **extra}))
    result = edh.run("isaac-lab-ppo", "--watch", "--yes", "--json")
    assert result.exit_code == 10, result.output
    final = lines(result)[-1]
    assert final["ok"] is False and final["error"]["code"] == "run-failed" and final["error"]["kind"] == kind
    assert final["data"]["final"]["kind"] == kind
    assert not edh.calls("DELETE", "job")


def test_watch_timeout_exits_6_and_the_run_continues(edh, clock):
    edh.transport.jobs_script = _scripted(("RUNNABLE", {}))
    result = edh.run("isaac-lab-ppo", "--watch", "--watch-timeout", "3m", "--yes", "--json")
    assert result.exit_code == 6
    final = lines(result)[-1]
    assert final["error"]["code"] == "timeout" and f"pai edh runs watch {RUN_ID}" in final["error"]["hint"]
    assert not edh.calls("DELETE", "job")


def test_ctrl_c_exits_130_and_cancels_nothing(edh, clock, monkeypatch):
    edh.transport.jobs_script = _scripted(("RUNNING", {"started": NOW}))
    count = {"n": 0}

    def interrupt(seconds):
        count["n"] += 1
        if count["n"] == 3:
            raise KeyboardInterrupt
        clock.sleep(seconds)

    monkeypatch.setattr(cmd_run, "_sleep", interrupt)
    result = edh.run("isaac-lab-ppo", "--watch", "--yes")
    assert result.exit_code == 130
    assert f"pai edh runs watch {RUN_ID}" in result.stderr
    assert not edh.calls("DELETE", "job")


def test_capacity_hint_after_ten_minutes(edh, clock):
    edh.transport.jobs_script = _scripted(*[("RUNNABLE", {})] * 11 + [
        ("SUCCEEDED", {"started": NOW, "stopped": NOW + timedelta(minutes=1), "exit_code": 0})])
    result = edh.run("isaac-lab-ppo", "--watch", "--yes")
    assert result.exit_code == 0, result.output
    assert result.stderr.count("still waiting for capacity after 10 minutes") == 1


def test_a_vanished_job_is_lost_only_after_three_listings(edh, clock):
    edh.transport.jobs_script = [lambda: []]
    result = edh.run("isaac-lab-ppo", "--watch", "--yes", "--json")
    assert result.exit_code == 10
    assert lines(result)[-1]["error"]["kind"] == "lost"
    assert len(edh.calls("GET", "jobs")) == 4                         # three misses over at least 3 minutes


def test_progress_and_result_come_from_the_run_records(edh, clock, monkeypatch):
    base = f"v1/runs/isaac-lab-ppo/{RUN_ID}/"
    s3 = FakeS3({(RECORDS, base + "heartbeat.json"): json.dumps({"progress": {"current": 9, "total": 10}}).encode(),
                 (RECORDS, base + "status.json"): json.dumps({"state": "succeeded",
                                                              "result": "iteration 10/10, mean reward 0.42"}).encode()})
    monkeypatch.setattr(cmd_run, "aws_session", lambda settings, region: FakeSession(s3))
    edh.transport.jobs_script = _scripted(("RUNNING", {"started": NOW}),
                                          ("SUCCEEDED", {"started": NOW, "stopped": NOW + timedelta(minutes=2),
                                                         "exit_code": 0}))
    result = edh.run("isaac-lab-ppo", "--watch", "--yes")
    assert result.exit_code == 0, result.output
    assert "iteration 9/10 (90%)" in result.stderr
    assert "result   iteration 10/10, mean reward 0.42" in result.stderr


def test_a_retried_run_that_succeeds_is_not_marked_failed_by_an_earlier_status(edh, clock, monkeypatch):
    base = f"v1/runs/isaac-lab-ppo/{RUN_ID}/"
    s3 = FakeS3({(RECORDS, base + "status.json"): json.dumps({"state": "failed", "kind": "host-terminated",
                                                              "attempt": 1}).encode()})
    monkeypatch.setattr(cmd_run, "aws_session", lambda settings, region: FakeSession(s3))
    edh.transport.jobs_script = _scripted(("RUNNING", {"started": NOW}), ("RUNNING", {"started": NOW}),
                                          ("SUCCEEDED", {"started": NOW, "stopped": NOW + timedelta(minutes=9),
                                                         "exit_code": 0}))
    result = edh.run("isaac-lab-ppo", "--watch", "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert lines(result)[-1]["data"]["final"]["state"] == "succeeded"


# =============================================================================================================
# EKS through pai.edh.eks_backend
# =============================================================================================================

class FakeEks(types.SimpleNamespace):
    """The interface cmd_run calls (EKS_INTERFACE), recording every call."""

    def __init__(self, state="ready"):
        super().__init__(calls=[], state=state)

    def entry_readiness(self, client, settings, entries, *, cluster=None):
        self.calls.append(("entry_readiness", sorted(entries), cluster))
        return {eid: {"state": self.state, "cluster": "pai-cosmos", "clusters": ["pai-cosmos"], "namespace": "edh-jobs",
                      "image": "registry.example.com/physical-ai/cosmos3-job@sha256:" + "b" * 64,
                      "instance_type": "g6e.4xlarge", "contract": "v1", "outputs_bucket": OUTPUTS}
                for eid in entries}

    def build_job_form(self, *, cluster, namespace, image, job_name, gpus, cpu, memory_gib, args, env, command=None):
        self.calls.append(("build_job_form", job_name))
        return {"image_uri": image, "eks_cluster": cluster, "namespace": namespace, "job_name": job_name,
                "cpu": str(cpu), "memory": str(memory_gib), "gpu": str(gpus),
                "envVars": json.dumps(env, separators=(",", ":"))}

    def submit_job(self, client, settings, form):
        self.calls.append(("submit_job", form["job_name"]))
        return {"name": form["job_name"], "cluster": form["eks_cluster"], "namespace": form["namespace"],
                "uid": "uid-1", "verified": True, "warnings": []}

    def list_jobs(self, client, settings, *, namespace=None):
        return []

    def cancel_job(self, client, settings, *, cluster, namespace, name):
        self.calls.append(("cancel_job", name))


def _cosmos_with_a_deployment_default() -> dict:
    lock = make_lock()
    compiled = lock["entries"]["cosmos3-nano-generate"]["compiled"]
    compiled["inputs"] = {"input_clip": {"kinds": ["video"], "format": "s3-uri", "env": "INPUT_S3_URI",
                                         "scopes": ["datasets"], "required": True, "flag": "--input-clip",
                                         "default": "{adoption.cosmos_default_input_clip}"}}
    return lock


def test_an_eks_run_takes_the_front_doors_default_for_a_deployment_valued_input(edh, monkeypatch):
    fake = FakeEks()
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: fake)
    harness = Harness(lock=_cosmos_with_a_deployment_default())
    dry = harness.run("cosmos3-nano-generate", "--prompt", "a red cube", "--dry-run")
    assert dry.exit_code == 0, dry.output
    assert "input     --input-clip the deployment's default (the EKS front door sets it)" in dry.output
    result = harness.run("cosmos3-nano-generate", "--prompt", "a red cube", "--yes", "--json")
    assert result.exit_code == 0, result.output
    record = cmd_run.read_record(doc(result)["data"]["run_id"])
    names = [e["name"] for e in json.loads(record["request"]["envVars"])]
    assert "INPUT_S3_URI" not in names, "the admission policy sets the deployment's default; the CLI never guesses it"
    explicit = harness.run("cosmos3-nano-generate", "--prompt", "a red cube", "--yes", "--json",
                           "--input-clip", "s3://example-datasets-bucket/groot-data/clip.mp4")
    sent = {e["name"]: e["value"] for e in json.loads(cmd_run.read_record(doc(explicit)["data"]["run_id"])["request"]["envVars"])}
    assert sent["INPUT_S3_URI"] == "s3://example-datasets-bucket/groot-data/clip.mp4"


def test_a_deployment_valued_input_is_still_required_where_no_front_door_fills_it(edh, monkeypatch):
    fake = FakeEks(state="not-deployed")
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: fake)
    result = Harness(lock=_cosmos_with_a_deployment_default()).run("cosmos3-nano-generate", "--prompt", "a red cube",
                                                                    "--yes", "--json")
    assert result.exit_code != 0


def test_eks_backend_gets_the_entry_values_and_submits_through_the_interface(edh, monkeypatch):
    fake = FakeEks()
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: fake)
    result = edh.run("cosmos3-nano-generate", "--prompt", "a red cube on a table", "--yes", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["backend"] == "eks" and data["k8s_job"].startswith("cosmos3-nano-generate-")
    assert [c[0] for c in fake.calls] == ["entry_readiness", "build_job_form", "submit_job"]
    assert fake.calls[0][1] == ["cosmos3-nano-generate", "gpu-check", "gr00t-n17-finetune", "isaac-lab-ppo",
                                "arena-g1-velocity-eval"] or "cosmos3-nano-generate" in fake.calls[0][1]
    record = cmd_run.read_record(data["run_id"])
    env = json.loads(record["request"]["envVars"])
    assert [e["name"] for e in env] == ["PAI_RUN_ID", "PAI_RUN_META", "PAI_EDH_PROFILE", "PAI_EDH_TIMEOUT_SECONDS",
                                        "PROMPT"]
    assert record["request"]["gpu"] == "1" and record["price"]["attempts"] == 1
    assert not edh.posts(), "EKS submits go through the EKS front door module, not the Batch path"


def test_eks_watch_ends_on_the_run_records_when_edh_lists_nothing(edh, clock, monkeypatch):
    fake = FakeEks()
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: fake)
    run_id = "cosmos3-nano-generate-261218-091205-7f3a"
    base = f"v1/runs/cosmos3-nano-generate/{run_id}/"
    s3 = FakeS3({(RECORDS, base + "status.json"): json.dumps({"state": "succeeded", "exit_code": 0,
                                                              "result": "1 clip"}).encode()})
    monkeypatch.setattr(cmd_run, "aws_session", lambda settings, region: FakeSession(s3))
    original = fake.entry_readiness

    def readiness(client, settings, entries, *, cluster=None):
        found = original(client, settings, entries, cluster=cluster)
        for value in found.values():
            value["records"] = f"s3://{RECORDS}/v1"
        return found

    fake.entry_readiness = readiness
    result = edh.run("cosmos3-nano-generate", "--prompt", "a red cube", "--watch", "--yes", "--json")
    assert result.exit_code == 0, result.output
    final = lines(result)[-1]["data"]["final"]
    assert final["state"] == "succeeded" and final["result"] == "1 clip"


def test_watching_eks_runs_without_the_eks_module_is_refused(edh):
    target = cmd_run.WatchTarget(run_id="cosmos3-nano-generate-261218-091205-7f3a", entry=None, backend="eks")
    out = cmd_batch._Out("runs.watch", True)
    with pytest.raises(cmd_batch.BatchFailure) as raised:
        cmd_run.watch_runs(None, out, edh.settings, edh.client, [target])
    assert raised.value.exit_code == 4 and "no EKS front-door support" in raised.value.message


def test_eks_needs_a_valid_label_user_name(edh, monkeypatch):
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: FakeEks())
    harness = Harness(user="jdoe.")
    result = harness.run("cosmos3-nano-generate", "--prompt", "x", "--yes", "--json")
    assert result.exit_code == 2 and "not a valid Kubernetes label value" in doc(result)["error"]["message"]


def test_auto_prefers_batch_then_eks(edh, monkeypatch):
    fake = FakeEks()
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: fake)
    assert doc(edh.run("gpu-check", "--yes", "--json"))["data"]["backend"] == "batch"
    edh.transport.definitions = []
    result = edh.run("gpu-check", "--yes", "--json")
    assert result.exit_code == 0, result.output
    assert doc(result)["data"]["backend"] == "eks"


def test_none_ready_lists_every_backend_and_suggests_a_ready_entry(edh):
    edh.transport.definitions = [d for d in edh.transport.definitions if d["tags"]["pai:workload"] != "gr00t-n17-finetune"]
    result = edh.run("gr00t-n17-finetune", "--dataset", f"s3://{DATASETS}/groot-data/x/", "--yes", "--json")
    assert result.exit_code == 4
    error = doc(result)["error"]
    assert "batch: not-deployed" in error["message"] and "eks: not-deployed" in error["message"]
    assert "Did you mean isaac-lab-ppo (ready on batch)?" in error["hint"]


# =============================================================================================================
# Local runs (handed to pai.edh.local_run)
# =============================================================================================================

def test_local_runs_are_handed_to_the_local_run_module(edh, monkeypatch):
    seen = {}

    class FakeLocal:
        @staticmethod
        def local_options(func):
            for option in reversed([click.option("--gpus", type=int, default=None),
                                    click.option("--mount-source", is_flag=True)]):
                func = option(func)
            return func

        @staticmethod
        def options_from(**kwargs):
            return kwargs

        @staticmethod
        def run_entry_locally(ctx, entry_id, **kwargs):
            seen.update(kwargs, entry=entry_id)

    monkeypatch.setattr(cmd_run, "local_module", lambda: FakeLocal)
    result = edh.run("isaac-lab-ppo", "--local", "--max-iterations", "50", "--mount-source", "--gpus", "1", "--yes")
    assert result.exit_code == 0, result.output
    assert seen["entry"] == "isaac-lab-ppo" and seen["flag_values"] == {"max_iterations": 50}
    assert seen["options"]["mount_source"] is True and seen["options"]["gpus"] == 1 and seen["yes"] is True
    assert seen["command"] == "run.isaac-lab-ppo"
    assert not edh.transport.calls, "a local run makes no EDH call from this module"
    help_text = edh.run("isaac-lab-ppo", "--help").stdout
    assert "Local options (with --local):" in help_text and "--mount-source" in help_text
    clash = edh.run("isaac-lab-ppo", "--local", "--backend", "batch", "--yes", "--json")
    assert clash.exit_code == 2 and "contradict" in doc(clash)["error"]["message"]


# =============================================================================================================
# `pai edh catalog`
# =============================================================================================================

def test_catalog_lists_readiness_and_the_smoke_cost(edh):
    result = edh.catalog("--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    rows = {r["id"]: r for r in data["entries"]}
    assert set(rows) == {"gpu-check", "isaac-lab-ppo", "arena-g1-velocity-eval", "gr00t-n17-finetune"}
    assert data["off_by_default"] == ["cosmos3-nano-generate"]
    assert rows["isaac-lab-ppo"]["backends"]["batch"]["state"] == "ready"
    assert rows["isaac-lab-ppo"]["backends"]["eks"]["state"] == "not-deployed"
    assert rows["isaac-lab-ppo"]["cost"]["expected"] == 1.15
    assert data["prices"] == [{"instance_type": "g6e.4xlarge", "hourly": 3.00424, "currency": "USD",
                               "source": "aws-price-list"}]
    gets = [c for c in edh.transport.calls if c["method"] == "GET"]
    assert len(gets) <= 3
    human = edh.catalog()
    assert "ENTRY" in human.stdout and "SMOKE COST" in human.stdout and "~$1.15" in human.stdout
    assert "Off by default: cosmos3-nano-generate (pai edh catalog --all)" in human.stdout
    assert len(edh.transport.calls) == len(gets), "a second listing within 60 s uses the cache"
    every = doc(edh.catalog("--all", "--json"))["data"]["entries"]
    assert "cosmos3-nano-generate" in {r["id"] for r in every}


def test_catalog_without_a_login_lists_the_entries_with_a_warning(monkeypatch):
    monkeypatch.setattr(cmd_run, "eks_backend", lambda: None)
    harness = Harness()
    harness.client = EdhClient(harness.settings, store=TokenStore(harness.settings, layers=("env",), environ={}),
                               transport=harness.transport)
    result = harness.catalog("--json")
    assert result.exit_code == 0, result.output
    assert any("pai edh login" in w for w in doc(result)["warnings"])
    assert {r["backends"]["batch"]["state"] for r in doc(result)["data"]["entries"]} == {"unknown"}


def test_catalog_show_and_the_portal_card(edh):
    shown = doc(edh.catalog("show", "isaac-lab-ppo", "--json"))["data"]
    assert shown["presets"]["smoke"]["max_runtime_s"] == 1800 and shown["settings"]["num_envs"]["flag"] == "--num-envs"
    assert shown["settings"]["task"]["help"] == "Isaac Lab task id."
    assert list(shown["settings"]) == ["task", "num_envs", "max_iterations", "framework"]
    card = edh.catalog("show", "isaac-lab-ppo", "--portal").stdout
    assert "1. Job definition: pai-dev-isaac-lab-ppo (latest revision). Job queue: pai-dev-isaac-lab." in card
    assert "the run stops itself after 1800 s" in card and "type 14400 for the full shape" in card
    assert "86400 counts as empty" in card and "Array size (the run refuses array jobs)" in card
    unknown = edh.catalog("show", "isaac-lab-pp", "--json")
    assert unknown.exit_code == 2 and "did you mean isaac-lab-ppo?" in doc(unknown)["error"]["message"]


# =============================================================================================================
# The command tree, help, the lock
# =============================================================================================================

def test_run_help_lists_entries_without_calling_edh(edh):
    result = edh.run("--help")
    assert result.exit_code == 0, result.output
    assert "isaac-lab-ppo" in result.stdout and "run `pai edh catalog` for readiness" in result.stdout
    assert not edh.transport.calls
    entry_help = edh.run("isaac-lab-ppo", "--help")
    assert entry_help.exit_code == 0
    text = entry_help.stdout
    for heading in ("Presets:", "Settings:", "Run options:"):
        assert heading in text
    assert "smoke (default)" in text and "--num-envs INTEGER RANGE" in text and "smoke 256" in text
    assert "Produces rl-checkpoint -> arena-g1-velocity-eval." in text
    assert not edh.transport.calls
    advanced = edh.run("gr00t-n17-finetune", "--help").stdout
    assert "Advanced settings:" in advanced and "--tune-visual / --no-tune-visual" in advanced


def test_run_without_an_entry_lists_the_ready_ones_and_exits_2(edh):
    result = edh.run("--json")
    assert result.exit_code == 2
    ready = doc(result)["data"]["ready"]
    assert {r["id"] for r in ready} == {"gpu-check", "isaac-lab-ppo", "arena-g1-velocity-eval", "gr00t-n17-finetune"}


def test_unknown_entry_suggests_the_close_one(edh):
    result = edh.run("isaac-lab-pp", "--yes")
    assert result.exit_code == 2 and "did you mean isaac-lab-ppo?" in result.stderr
    as_json = edh.run("--json", "isaac-lab-pp")
    assert as_json.exit_code == 2 and "did you mean" in doc(as_json)["error"]["message"]


def test_a_lock_that_needs_a_newer_cli_is_refused(edh):
    harness = Harness(lock=make_lock(min_cli_version="99.0.0"))
    result = harness.catalog("--json")
    assert result.exit_code == 2 and "needs pai 99.0.0 or later" in doc(result)["error"]["message"]
    other = Harness(lock={"schema": "something-else"})
    assert other.catalog("--json").exit_code == 2


def test_a_missing_lock_file_says_how_to_make_it(edh, tmp_path):
    obj = edh.obj()
    obj["catalog_lock"] = str(tmp_path / "missing.lock.json")
    result = CliRunner().invoke(cmd_run.catalog_group, ["--json"], obj=obj)
    assert result.exit_code == 2 and "pai edh catalog compile" in doc(result)["error"]["hint"]


def test_registration_keeps_another_modules_catalog_commands(monkeypatch):
    monkeypatch.setattr(cmd_run.catalog_group, "commands", dict(cmd_run.catalog_group.commands))  # restored after
    group = click.Group("edh")
    other = click.Group("catalog")
    other.add_command(click.Command("compile-test-only", callback=lambda: None))
    group.add_command(other)
    cmd_run.register(group)
    assert group.commands["catalog"] is cmd_run.catalog_group
    assert {"list", "show", "compile-test-only"} <= set(group.commands["catalog"].commands)
    assert group.commands["run"] is cmd_run.run_group


def test_pai_edh_run_through_the_edh_group(edh):
    from pai.commands import edh as edh_command

    cli = click.Group("pai")
    edh_command.register(cli)
    result = CliRunner().invoke(cli, ["edh", "--json", "run", "isaac-lab-ppo", "--dry-run"], obj=edh.obj())
    assert result.exit_code == 0, result.output
    assert doc(result)["command"] == "run.isaac-lab-ppo"


def test_batch_submit_uses_the_catalog_policy_for_catalog_definitions(edh, monkeypatch):
    monkeypatch.setattr(cmd_batch, "hourly_price_usd", lambda *args, **kwargs: None)
    obj = edh.obj()
    run_batch = lambda *args: CliRunner().invoke(cmd_batch.batch, list(args), obj=obj)  # noqa: E731
    refused = run_batch("submit", "--definition", "pai-dev-isaac-lab-ppo", "--command", "bash -c id", "--yes",
                        "--json")
    assert refused.exit_code == 2 and "does not allow command overrides" in doc(refused)["error"]["message"]
    prefix = run_batch("submit", "--definition", "pai-dev-isaac-lab-ppo", "--env", "CHECKPOINT_PREFIX=checkpoints/x",
                       "--yes", "--json")
    assert prefix.exit_code == 2 and "edh-runs/isaac-lab-ppo/" in doc(prefix)["error"]["message"]
    known = run_batch("submit", "--definition", "pai-dev-isaac-lab-ppo", "--env", "NUM_ENVS=64", "--env",
                      "NUM_EVNS=1", "--yes", "--json")
    assert known.exit_code == 0, known.output
    warnings = doc(known)["warnings"]
    assert any("NUM_EVNS is not a documented setting" in w for w in warnings)
    assert not any("NUM_ENVS is not a documented" in w for w in warnings)
    assert any("pai edh run isaac-lab-ppo" in w for w in warnings)
    obj_without_lock = {"settings": edh.settings, "client": edh.client, "catalog_lock": "/nonexistent/lock.json"}
    blind = CliRunner().invoke(cmd_batch.batch, ["submit", "--definition", "pai-dev-isaac-lab-ppo", "--command",
                                                 "batch-train", "--yes", "--json"], obj=obj_without_lock)
    assert blind.exit_code == 2 and "cannot be checked" in doc(blind)["error"]["message"]
