"""Tests for local runs of catalog entries (``pai edh run <entry> --local``, pai/edh/local_run.py).

Nothing here runs a container runtime, a GPU tool or AWS. A fake host plays podman, docker, nvidia-smi and nvidia-ctk
(it records every call with its argv and environment), a fake Popen plays the container, a fake AWS session hands out
a fake ECR client, and EDH's definition listing comes from the real ``EdhClient`` over a fake transport. The tests
check:

* the golden Podman and Docker argv: CDI devices, ``--shm-size``, ulimits, the run-directory mounts, and every value
  passed by name (never on the command line);
* the same image digest, command and environment as the AWS Batch request of the same run;
* no EDH token and no AWS credentials reach the container by default; ``--aws-profile`` mounts ``~/.aws`` read-only;
* exit 2 without a runtime or a GPU, 3 when the pull is denied, 4 for an entry without a local backend;
* no ``--entrypoint`` for run-contract images (the override travels in ``PAI_RUN_CONTRACT``); constants come from
  the deployed definition; a resolved archive constant or an S3 input needs AWS credentials;
* dry runs write nothing; real runs record owner-only files, redact the log and map exit codes (0, 10, 130).
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import stat
import subprocess
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from pai.edh import cmd_pipeline
from pai.edh import local_run as lr
from pai.edh.client import EdhClient
from pai.edh.config import EdhSettings
from pai.edh.credentials import TokenStore

ACCOUNT = "111122223333"
REGION = "eu-west-1"
HOST = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
TOKEN = "edh_" + "L" * 48
USER = "jdoe"
CLUSTER = "edh-test1"
API = "/api/containers/batch"
NOW = datetime(2026, 12, 18, 9, 12, 5, tzinfo=timezone.utc)
DIGEST_ISAAC = "sha256:" + "a1" * 32
DIGEST_GROOT = "sha256:" + "b2" * 32
DIGEST_BASE = "sha256:" + "c3" * 32
IMAGE_ISAAC = f"{HOST}/physical-ai/isaac-lab@{DIGEST_ISAAC}"
IMAGE_GROOT = f"{HOST}/physical-ai/gr00t-training@{DIGEST_GROOT}"
OUTPUTS_BUCKET = f"pai-dev-checkpoints-{ACCOUNT}"
RECORDS = f"s3://pai-dev-run-records-{ACCOUNT}/v1"
DATASETS = f"pai-dev-datasets-{ACCOUNT}"
ARCHIVE = f"s3://{DATASETS}/archives/groot-n17-base.tar"
PROFILE = "pai-example-profile"
GPU_SCRIPT = ("nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader && python3 -c "
              "\"import torch; print('PAI_GPU_CHECK ok')\"")


# ----------------------------------------------------------------------------------------------- the catalog lock

def _digest(name: str) -> str:
    return "sha256:" + hashlib.sha256(name.encode()).hexdigest()


ISAAC_LAB_PPO = {
    "title": "Isaac Lab PPO, 1 GPU", "category": "training", "family": "isaac-lab",
    "image": {"key": "isaac-lab", "contract": "v1"},
    "entrypoint": {"cmd": ["batch-train"]},
    "resources": {"gpus": 1, "gpu_memory_min_gib": 40, "rt_cores": True, "vcpus": 16, "memory_mib": 60000,
                  "shm_mib": 16384, "scratch_gib": 100},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab", "retry_on_host_failure": True},
                 "eks": {"pool": "gpu", "cpu": 14, "memory_gib": 100},
                 "local": {"supported": True, "min_gpu_memory_gib": 24, "collect": ["/tmp/checkpoints"],
                           "dev_mounts": [{"src": "containers/isaac-lab/batch-train-entrypoint.sh",
                                           "dst": "/opt/ml/code/batch-train"},
                                          {"src": "training", "dst": "/workspace/training"}]}},
    "settings": {
        "framework": {"env": "FRAMEWORK", "type": "enum", "choices": ["rsl_rl", "skrl", "rl_games"], "default": "rsl_rl"},
        "max_iterations": {"env": "MAX_ITERATIONS", "type": "integer", "min": 1, "max": 100000, "default": 1500},
        "num_envs": {"env": "NUM_ENVS", "type": "integer", "min": 1, "max": 65536, "default": 4096},
        "task": {"env": "TASK", "type": "string", "pattern": "^Isaac-[A-Za-z0-9-]+-v[0-9]+$", "max_length": 120,
                 "default": "Isaac-Velocity-Flat-G1-v0"},
    },
    "constants": {"ACCEPT_EULA": "Y", "AWS_DEFAULT_REGION": "{aws.region}", "AWS_REGION": "{aws.region}",
                  "PRIVACY_CONSENT": "Y", "PROC_PER_NODE": "1"},
    "presets": {"full": {"max_runtime": "4h", "expected": {"duration": "30m", "source": "documented"}},
                "smoke": {"settings": {"max_iterations": 10, "num_envs": 256}, "max_runtime": "30m",
                          "expected": {"duration": "8m", "source": "inferred"}}},
    "default_preset": "smoke", "portal_preset": "smoke",
    "limits": {"max_runtime": "8h", "startup_allowance": "15m"},
    "outputs": {"env": {"CHECKPOINT_BUCKET": "{outputs.bucket}", "CHECKPOINT_PREFIX": "{outputs.prefix}"},
                "local_dir": "/tmp/checkpoints", "collect_on_failure": ["/tmp/checkpoints"]},
    "produces": [{"kind": "rl-checkpoint", "attributes": {"framework": "{settings.framework}", "task": "{settings.task}"}}],
    "policy": {"allow_command_override": False, "allow_unlisted_env": False},
}

GR00T_N17 = {
    "title": "GR00T N1.7 fine-tune, 1 GPU", "category": "training", "family": "gr00t",
    "image": {"key": "gr00t-training-n17", "contract": "v1"},
    "entrypoint": {"cmd": ["batch-train"]},
    "resources": {"gpus": 1, "gpu_memory_min_gib": 32, "vcpus": 16, "memory_mib": 122880, "shm_mib": 16384,
                  "scratch_gib": 200,
                  "ulimits": [{"name": "memlock", "soft": -1, "hard": -1},
                              {"name": "stack", "soft": 67108864, "hard": 67108864}]},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "gr00t", "retry_on_host_failure": True},
                 "local": {"supported": True, "min_gpu_memory_gib": 32, "collect": ["/opt/ml/model"]}},
    "settings": {
        "batch_size": {"env": "BATCH_SIZE", "type": "integer", "min": 1, "max": 512, "default": 2},
        "embodiment": {"env": "EMBODIMENT_CONFIG", "type": "enum", "choices": ["g1_dex3", "ur3"], "default": "g1_dex3"},
        "grad_accum_steps": {"env": "GRAD_ACCUM_STEPS", "type": "integer", "min": 1, "max": 64, "default": 8},
        "max_steps": {"env": "MAX_STEPS", "type": "integer", "min": 1, "max": 200000, "default": 5000},
        "tune_visual": {"env": "TUNE_VISUAL", "type": "boolean", "format": "01", "default": False},
    },
    "inputs": {"dataset": {"kinds": ["lerobot-dataset"], "format": "s3-prefix", "env": "DATASET_S3_URI",
                           "scopes": ["datasets"], "required": True, "default": "{adoption.gr00t_n17_dataset}",
                           "flag": "--dataset",
                           "local": {"mount": "/opt/ml/input/data/training", "unset": ["DATASET_S3_URI"]}}},
    "constants": {"AWS_DEFAULT_REGION": "{aws.region}", "AWS_REGION": "{aws.region}", "BASE_MODEL": "nvidia/GR00T-N1.7-3B",
                  "COSMOS_REASON2_ARCHIVE_S3_URI": "{adoption.cosmos_reason2_archive}",
                  "COSMOS_REASON2_SHA256": "{adoption.cosmos_reason2_sha256}",
                  "GROOT_BASE_MODEL_ARCHIVE_S3_URI": "{adoption.gr00t_n17_base_model_archive}",
                  "GROOT_BASE_MODEL_SHA256": "{adoption.gr00t_n17_base_model_sha256}"},
    "constant_groups": {"offline_archives": {"members": ["GROOT_BASE_MODEL_ARCHIVE_S3_URI", "GROOT_BASE_MODEL_SHA256",
                                                        "COSMOS_REASON2_ARCHIVE_S3_URI", "COSMOS_REASON2_SHA256"],
                                            "required": False}},
    "reads_constants": ["GROOT_BASE_MODEL_ARCHIVE_S3_URI", "COSMOS_REASON2_ARCHIVE_S3_URI"],
    "rules": [{"rule": "divisible", "setting": "batch_size", "by": "gpus",
               "message": "--batch-size must be divisible by the GPU count."},
              {"rule": "requires-gpus", "setting": "tune_visual", "equals": True, "min": 4,
               "message": "--tune-visual needs 4 GPUs - use gr00t-n17-finetune-4gpu."}],
    "presets": {"full": {"settings": {"max_steps": 5000}, "max_runtime": "14h",
                         "expected": {"duration": "12h", "source": "inferred"}},
                "smoke": {"settings": {"batch_size": 2, "grad_accum_steps": 8, "max_steps": 15}, "max_runtime": "1h",
                          "expected": {"duration": "8m", "source": "documented"}}},
    "default_preset": "smoke", "portal_preset": "smoke",
    "limits": {"max_runtime": "24h", "startup_allowance": "30m"},
    "outputs": {"env": {"CHECKPOINT_BUCKET": "{outputs.bucket}", "CHECKPOINT_PREFIX": "{outputs.prefix}"},
                "local_dir": "/opt/ml/model", "collect_on_failure": ["/opt/ml/model"]},
    "produces": [{"kind": "gr00t-checkpoint", "attributes": {"model": "n17", "embodiment": "{settings.embodiment}"}}],
    "policy": {"allow_command_override": False, "allow_unlisted_env": False},
}

GPU_CHECK_GR00T = {
    "title": "GPU check on the GR00T compute (1 GPU)", "category": "check", "family": "platform",
    "image": {"key": "gr00t-training-n17", "contract": "v1", "requires_contract": True},
    "entrypoint": {"entrypoint": ["/bin/bash", "-c"], "cmd": [GPU_SCRIPT]},
    "resources": {"gpus": 1, "gpu_memory_min_gib": 16, "vcpus": 4, "memory_mib": 16384, "shm_mib": 1024},
    "backends": {"preferred": ["batch"], "batch": {"component": "gr00t"}, "eks": False, "local": {"supported": True}},
    "presets": {"default": {"max_runtime": "15m", "expected": {"duration": "2m", "source": "inferred"}}},
    "default_preset": "default", "portal_preset": "default",
    "limits": {"max_runtime": "30m", "startup_allowance": "30m"},
    "policy": {"allow_command_override": False, "allow_unlisted_env": False},
}

ARENA_VELOCITY = {
    "title": "Arena G1 velocity evaluation", "category": "evaluation", "family": "arena",
    "image": {"key": "arena-g1-velocity", "contract": "v1", "requires_contract": True},
    "entrypoint": {"cmd": []},
    "resources": {"gpus": 1, "gpu_memory_min_gib": 24, "vcpus": 16, "memory_mib": 122880, "shm_mib": 16384},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab", "retry_on_host_failure": True},
                 "local": {"supported": False, "requires_aws": True, "collect": ["/tmp/g1vel/out"]}},
    "settings": {"num_envs": {"env": "NUM_ENVS", "type": "integer", "min": 1, "max": 64, "default": 16}},
    "inputs": {"checkpoint": {"kinds": ["rl-checkpoint"], "format": "bucket-prefix", "env_bucket": "DATA_BUCKET",
                              "env_prefix": "CHECKPOINT_PREFIX", "required": True, "flag": "--checkpoint"}},
    "presets": {"eval": {"max_runtime": "1h", "expected": {"duration": "10m", "source": "inferred"}}},
    "default_preset": "eval", "portal_preset": "eval",
    "limits": {"max_runtime": "2h", "startup_allowance": "20m"},
    "produces": [{"kind": "arena-results"}],
}

GPU_CHECK = {
    "title": "GPU check (1 GPU)", "category": "check", "family": "platform",
    "image": {"key": "isaac-lab", "contract": "v1"},
    "entrypoint": {"cmd": ["bash", "-c", GPU_SCRIPT]},
    "resources": {"gpus": 1, "gpu_memory_min_gib": 16, "vcpus": 4, "memory_mib": 16384, "shm_mib": 1024},
    "backends": {"preferred": ["batch", "eks"], "batch": {"component": "isaac-lab"}, "local": {"supported": True}},
    "presets": {"default": {"max_runtime": "15m", "expected": {"duration": "2m", "source": "inferred"}}},
    "default_preset": "default", "portal_preset": "default",
    "limits": {"max_runtime": "30m", "startup_allowance": "15m"},
}


def make_lock() -> dict:
    entries = {}
    for eid, compiled in (("isaac-lab-ppo", ISAAC_LAB_PPO), ("gr00t-n17-finetune", GR00T_N17),
                          ("gpu-check-gr00t", GPU_CHECK_GR00T), ("arena-g1-velocity-eval", ARENA_VELOCITY),
                          ("gpu-check", GPU_CHECK)):
        entries[eid] = {"version": 1, "digest": _digest(eid), "origin": "builtin",
                        "docs": {"title": compiled["title"], "maturity": "preview"},
                        "compiled": dict(copy.deepcopy(compiled), id=eid, version=1)}
    return {"schema": lr.LOCK_SCHEMA, "generated_by": "pai 0.1.0", "min_cli_version": "0.1.0",
            "catalog_digest": _digest("catalog"),
            "images": {"isaac-lab": {"repository": "{project}/isaac-lab", "tag": "3.0.0-beta2-g1"},
                       "gr00t-training-n17": {"repository": "{project}/gr00t-training", "tag_pattern": "^n17-[0-9]{8}$"},
                       "arena-g1-velocity": {"repository": "{project}/isaac-lab", "tag": "arena-g1-velocity"}},
            "entries": entries, "pipelines": {}}


def contract(entry_id: str, *, entrypoint=None, local_dir="/tmp/checkpoints") -> str:
    return json.dumps({"v": 1, "entry": entry_id, "records": RECORDS,
                       "outputs": {"bucket": OUTPUTS_BUCKET, "base": f"edh-runs/{entry_id}",
                                   "env": {"CHECKPOINT_BUCKET": "{outputs.bucket}",
                                           "CHECKPOINT_PREFIX": "{outputs.prefix}"},
                                   "local_dir": local_dir},
                       "collect_on_failure": [local_dir], "observe": {}, "record_env": [], "entrypoint": entrypoint,
                       "log_sync_seconds": 300, "upload_grace_seconds": None, "max_runtime_s": 28800,
                       "default_runtime_s": 1800, "startup_s": 900}, separators=(",", ":"))


def definition(entry_id: str, env: list, *, image=IMAGE_ISAAC, command=("batch-train",), revision=4,
               queue="pai-dev-isaac-lab", run_contract: str | None = "auto") -> dict:
    environment = [{"name": n, "value": v} for n, v in env]
    environment.append({"name": "PAI_CATALOG", "value": f"v1/1/{_digest(entry_id)[7:19]}"})
    environment.append({"name": "PAI_BACKEND", "value": "batch"})
    environment.append({"name": "PAI_EDH_PROFILE", "value": entry_id})
    if run_contract == "auto":
        run_contract = contract(entry_id)
    if run_contract:
        environment.append({"name": "PAI_RUN_CONTRACT", "value": run_contract})
    return {"jobDefinitionName": f"pai-dev-{entry_id}", "revision": revision, "status": "ACTIVE", "type": "container",
            "jobDefinitionArn": f"arn:aws:batch:{REGION}:{ACCOUNT}:job-definition/pai-dev-{entry_id}:{revision}",
            "containerProperties": {"image": image, "command": list(command), "environment": environment},
            "timeout": {"attemptDurationSeconds": 1800}, "retryStrategy": {"attempts": 2},
            "platformCapabilities": ["EC2"],
            "tags": {"pai:workload": entry_id, "pai:protected": "true", "pai:queue": queue,
                     "pai:instance-type": "g6e.4xlarge", f"edh:visibility:{CLUSTER}": "true"}}


ISAAC_DEF_ENV = [("FRAMEWORK", "rsl_rl"), ("MAX_ITERATIONS", "10"), ("NUM_ENVS", "256"),
                 ("TASK", "Isaac-Velocity-Flat-G1-v0"), ("ACCEPT_EULA", "Y"), ("AWS_DEFAULT_REGION", REGION),
                 ("AWS_REGION", REGION), ("PRIVACY_CONSENT", "Y"), ("PROC_PER_NODE", "1")]
GROOT_DEF_ENV = [("BATCH_SIZE", "2"), ("EMBODIMENT_CONFIG", "g1_dex3"), ("GRAD_ACCUM_STEPS", "8"), ("MAX_STEPS", "15"),
                 ("TUNE_VISUAL", "0"), ("DATASET_S3_URI", f"s3://{DATASETS}/groot-data/pick_place_data/"),
                 ("AWS_DEFAULT_REGION", REGION), ("AWS_REGION", REGION), ("BASE_MODEL", "nvidia/GR00T-N1.7-3B"),
                 ("COSMOS_REASON2_ARCHIVE_S3_URI", f"s3://{DATASETS}/archives/cosmos-reason2.tar"),
                 ("COSMOS_REASON2_SHA256", "d" * 64), ("GROOT_BASE_MODEL_ARCHIVE_S3_URI", ARCHIVE),
                 ("GROOT_BASE_MODEL_SHA256", "e" * 64)]


def default_definitions() -> list:
    return [definition("isaac-lab-ppo", ISAAC_DEF_ENV),
            definition("gr00t-n17-finetune", GROOT_DEF_ENV, image=IMAGE_GROOT, queue="pai-dev-gr00t"),
            definition("gpu-check-gr00t", [], image=IMAGE_GROOT, queue="pai-dev-gr00t", command=(GPU_SCRIPT,),
                       run_contract=contract("gpu-check-gr00t", entrypoint=["/bin/bash", "-c"]))]


# ----------------------------------------------------------------------------------------------- EDH fake

class FakeTransport:
    """EDH's Batch listings; records every request (no sockets)."""

    def __init__(self, definitions: list):
        self.definitions = definitions
        self.calls: list = []

    def send(self, method, target, headers, body, timeout, max_bytes=None):
        parts = urllib.parse.urlsplit(target)
        self.calls.append({"method": method, "path": parts.path, "headers": dict(headers),
                           "form": dict(urllib.parse.parse_qsl(body.decode())) if body else {}})
        if method == "GET" and parts.path == f"{API}/job_definition":
            return 200, {"Content-Type": "application/json"}, json.dumps(
                {"success": True, "message": self.definitions}).encode()
        return 404, {"Content-Type": "text/plain"}, b"Not Found"


def edh(definitions=None, *, region=REGION):
    settings = EdhSettings(cluster_id=CLUSTER, endpoint="https://edh.example.com", user=USER, region=region)
    transport = FakeTransport(default_definitions() if definitions is None else definitions)
    store = TokenStore(settings, layers=("env",), environ={"PAI_EDH_TOKEN": TOKEN, "PAI_EDH_USER": USER})
    client = EdhClient(settings, store=store, transport=transport, sleep=lambda _s: None)
    return settings, client, transport


# ----------------------------------------------------------------------------------------------- host fakes

class ClientError(Exception):
    """Shaped like botocore's ClientError."""

    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "refused"}}


class FakeEcr:
    def __init__(self, digest=DIGEST_BASE, denied=False, tags=("n17-20261201", "n17-20261210")):
        self.digest, self.denied, self.tags = digest, denied, tags
        self.calls: list = []

    def get_authorization_token(self):
        self.calls.append("token")
        if self.denied:
            raise ClientError("AccessDeniedException")
        token = base64.b64encode(b"AWS:ecr-password-" + b"x" * 40).decode()
        return {"authorizationData": [{"authorizationToken": token, "proxyEndpoint": f"https://{HOST}",
                                       "expiresAt": datetime(2030, 1, 1, tzinfo=timezone.utc)}]}

    def batch_get_image(self, repositoryName, imageIds, acceptedMediaTypes):
        self.calls.append(("image", repositoryName, imageIds[0]))
        digest = imageIds[0].get("imageDigest") or self.digest
        return {"images": [{"imageId": dict(imageIds[0], imageDigest=digest)}], "failures": []}

    def describe_images(self, **kwargs):
        self.calls.append(("describe", kwargs["repositoryName"]))
        return {"imageDetails": [{"imageTags": [tag], "imagePushedAt": float(i)} for i, tag in enumerate(self.tags)]}


class FakeSession:
    def __init__(self, method="iam-role", ecr=None):
        self.method, self.ecr = method, ecr or FakeEcr()

    def get_credentials(self):
        return SimpleNamespace(method=self.method) if self.method else None

    def client(self, name, region_name=None):
        assert name == "ecr", name
        return self.ecr


class FakePopen:
    def __init__(self, host, argv, env=None, **kwargs):
        host.popen_calls.append({"argv": list(argv), "env": dict(env or {})})
        self.host = host
        self.stdout = iter(line + "\n" for line in host.container_lines)
        self.returncode = None
        self.signals: list = []
        self._interrupt = host.interrupt

    def wait(self, timeout=None):
        if self._interrupt:
            self._interrupt = False
            raise KeyboardInterrupt
        self.returncode = 130 if self.host.interrupt else self.host.exit_code
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)

    def kill(self):
        self.signals.append("kill")


class FakeHost:
    """podman/docker, nvidia-smi and nvidia-ctk on a fake machine."""

    def __init__(self, tmp_path: Path, *, gpus=1, memory_mib=46068, runtimes=("podman",), present=True,
                 cdi=None, exit_code=0, lines=("PAI_GPU_CHECK ok",)):
        self.gpus, self.memory_mib, self.runtimes, self.present = gpus, memory_mib, runtimes, present
        self.cdi = list(cdi) if cdi is not None else (["nvidia.com/gpu=all"] + [f"nvidia.com/gpu={i}" for i in
                                                                                range(gpus)])
        self.calls: list = []
        self.popen_calls: list = []
        self.exit_code = exit_code
        self.container_lines = list(lines)
        self.interrupt = False
        self.home = tmp_path / "home"
        self.home.mkdir(exist_ok=True)

    def which(self, name, path=None):
        tools = set(self.runtimes) | ({"nvidia-smi", "nvidia-ctk"} if self.gpus else set())
        return f"/usr/bin/{name}" if name in tools else None

    def run(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), "env": dict(kwargs.get("env") or {}), "input": kwargs.get("input")})
        tool, rest = os.path.basename(argv[0]), list(argv[1:])

        def done(code=0, out="", err=""):
            return subprocess.CompletedProcess(argv, code, out, err)

        if tool == "nvidia-smi" and rest == ["-L"]:
            return done(0, "".join(f"GPU {i}: NVIDIA L40S (UUID: GPU-{i})\n" for i in range(self.gpus)))
        if tool == "nvidia-smi":
            return done(0, "".join(f"{self.memory_mib}\n" for _ in range(self.gpus)))
        if tool == "nvidia-ctk":
            return done(0, "\n".join(self.cdi) + "\n")
        if tool in ("podman", "docker"):
            if rest[:2] == ["image", "inspect"]:
                return done(0 if self.present else 1)
            if rest[:1] == ["info"]:
                return done(0, "/var/lib/containers/storage\n")
            if "pull" in rest:
                self.present = True
                return done(0)
            if rest[:1] == ["tag"]:
                return done(0)
        return done(1, "", "unexpected call")

    def obj(self, *, settings=None, client=None, session=None, environ=None, **extra) -> dict:
        env = {"PATH": "/usr/bin", "HOME": str(self.home), "PAI_EDH_TOKEN": TOKEN,
               "AWS_ACCESS_KEY_ID": "AKIA" + "Q" * 16, "AWS_SECRET_ACCESS_KEY": "s" * 40}
        env.update(environ or {})
        values = {"lock": make_lock(), "environ": env, "which": self.which, "runner": self.run,
                  "popen": lambda argv, **kw: FakePopen(self, argv, **kw), "cdi_dirs": [str(self.home / "no-cdi")],
                  "aws_session": session, "uid": 1000, "disk_free": lambda path: 500 * 2**30,
                  "getrlimit": lambda name: (-1, -1), "home": str(self.home), "clock": lambda: NOW, "tty": False}
        if settings is not None:
            values["settings"] = settings
        if client is not None:
            values["client"] = client
        values.update(extra)
        return values


# ----------------------------------------------------------------------------------------------- the CLI glue

@click.command("run")
@click.argument("entry_id")
@click.option("--preset", default=None)
@click.option("--set", "set_pairs", multiple=True)
@click.option("--input", "inputs", multiple=True, help="KEY=VALUE")
@click.option("--max-runtime", default=None)
@click.option("--allow-long", is_flag=True)
@click.option("--name", default=None)
@click.option("--label", default=None)
@click.option("--dry-run", is_flag=True)
@click.option("--yes", is_flag=True)
@click.option("--json", "as_json", is_flag=True)
@lr.local_options
@click.pass_context
def run_cmd(ctx, entry_id, preset, set_pairs, inputs, max_runtime, allow_long, name, label, dry_run, yes,
            as_json, gpus, mount_source, aws_profile, out_dir, runtime_choice, limit_resources, pass_env):
    """What `pai edh run ENTRY --local` hands to local_run (the flags of cmd_run)."""
    lr.run_entry_locally(ctx, entry_id, preset=preset, set_pairs=set_pairs,
                         inputs=dict(item.split("=", 1) for item in inputs), max_runtime=max_runtime,
                         allow_long=allow_long, name=name, label=label,
                         options=lr.options_from(gpus, mount_source, aws_profile, out_dir, runtime_choice,
                                                 limit_resources, pass_env),
                         dry_run=dry_run, yes=yes, as_json=as_json)


def invoke(obj: dict, *args):
    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    return runner.invoke(run_cmd, list(args), obj=obj)


def doc(result) -> dict:
    return json.loads(result.stdout)


def run_dir_of(host: FakeHost, run_id: str) -> str:
    return os.path.realpath(str(host.home / "pai-runs")) + f"/{run_id}"


# ----------------------------------------------------------------------------------------------- golden argv

def test_golden_podman_argv_for_a_deployed_run_contract_entry(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, transport = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--name", "isaac-lab-ppo-local-01",
                    "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    run_dir = run_dir_of(host, "isaac-lab-ppo-local-01")
    names = ["ACCEPT_EULA", "AWS_DEFAULT_REGION", "AWS_REGION", "PRIVACY_CONSENT", "PROC_PER_NODE", "PAI_CATALOG",
             "FRAMEWORK", "MAX_ITERATIONS", "NUM_ENVS", "TASK", "PAI_RUN_ID", "PAI_RUN_META",
             "PAI_EDH_TIMEOUT_SECONDS", "PAI_BACKEND", "PAI_EDH_PROFILE", "PAI_RUN_CONTRACT"]
    expected = ["/usr/bin/podman", "run", "--rm", "--device", "nvidia.com/gpu=all"]
    for name in names:
        expected += ["--env", name]
    expected += ["--volume", f"{run_dir}/outputs/0:/tmp/checkpoints", "--volume", f"{run_dir}/record:/pai/run",
                 "--shm-size", "16384m", "--name", "isaac-lab-ppo-local-01", IMAGE_ISAAC, "batch-train"]
    assert data["argv"] == expected
    env = data["env"]
    assert env["NUM_ENVS"] == "256" and env["MAX_ITERATIONS"] == "10"          # the smoke preset
    assert env["PAI_BACKEND"] == "local" and env["PAI_EDH_PROFILE"] == "isaac-lab-ppo"
    assert env["PAI_EDH_TIMEOUT_SECONDS"] == "1800"
    local_contract = json.loads(env["PAI_RUN_CONTRACT"])
    assert local_contract["records"] == "file:///pai/run"
    assert local_contract["outputs"]["bucket"] is None and local_contract["outputs"]["env"] == {}
    assert "CHECKPOINT_BUCKET" not in env and "CHECKPOINT_PREFIX" not in env  # entrypoints skip their uploads
    meta = json.loads(env["PAI_RUN_META"])
    assert meta["by"] == USER and meta["preset"] == "smoke" and meta["submitted"] == "2026-12-18T09:12:05Z"
    assert data["contract"] == "v1" and data["image_source"] == "definition" and data["pull"] is False
    # only EDH's listing was read, with the token in its header
    assert [c["method"] for c in transport.calls] == ["GET"]


def test_golden_docker_argv_with_ulimits_and_a_local_dataset(tmp_path):
    host = FakeHost(tmp_path, runtimes=("docker",))
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    settings, client, _ = edh()
    aws = host.home / ".aws"
    aws.mkdir()
    (aws / "config").write_text("[profile x]\n")
    result = invoke(host.obj(settings=settings, client=client), "gr00t-n17-finetune", "--name", "gr00t-local-01",
                    "--input", f"dataset={dataset}", "--aws-profile", PROFILE, "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    argv = data["argv"]
    run_dir = run_dir_of(host, "gr00t-local-01")
    assert argv[:9] == ["/usr/bin/docker", "run", "--rm", "--device", "nvidia.com/gpu=all", "--ulimit",
                        "memlock=-1:-1", "--ulimit", "stack=67108864:67108864"]
    volumes = [argv[i + 1] for i, a in enumerate(argv) if a == "--volume"]
    assert volumes == [f"{run_dir}/outputs/0:/opt/ml/model", f"{run_dir}/record:/pai/run",
                       f"{os.path.realpath(dataset)}:/opt/ml/input/data/training:ro", f"{aws}:/root/.aws:ro"]
    assert argv[-2:] == [IMAGE_GROOT, "batch-train"]
    assert "DATASET_S3_URI" not in data["env"]                       # the local folder replaces the S3 dataset
    assert data["env"]["AWS_PROFILE"] == PROFILE
    assert data["env"]["AWS_CONFIG_FILE"] == "/root/.aws/config"
    assert data["aws"] == f"profile {PROFILE}"
    assert any("can read every profile" in w for w in doc(result)["warnings"])


def test_values_are_passed_by_name_only(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--set", "num_envs=64", "--yes",
                    "--name", "isaac-lab-ppo-local-02")
    assert result.exit_code == 0, result.output
    call = host.popen_calls[0]
    argv = call["argv"]
    env_items = [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]
    assert env_items and all("=" not in item for item in env_items)
    assert call["env"]["NUM_ENVS"] == "64"
    assert not any("Isaac-Velocity" in a or "rsl_rl" in a for a in argv)


def test_two_gpu_machine_gets_one_indexed_device(tmp_path):
    host = FakeHost(tmp_path, gpus=2)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    argv = doc(result)["data"]["argv"]
    assert argv[3:5] == ["--device", "nvidia.com/gpu=0"] and "nvidia.com/gpu=all" not in argv


# ----------------------------------------------------------------------------------------------- parity with Batch

def test_the_same_image_command_and_environment_as_the_batch_request(tmp_path):
    host = FakeHost(tmp_path)
    lock = make_lock()
    entry = lr.find_entry(lock, "isaac-lab-ppo")
    deployed = definition("isaac-lab-ppo", ISAAC_DEF_ENV)
    preset, values = lr.resolve_settings(entry, "smoke", {"max_iterations": "20"})
    meta = lr.run_meta(preset=preset, user=USER, submitted="2026-12-18T09:12:05Z")
    request = lr.RunRequest(entry=entry, run_id="isaac-lab-ppo-parity-01", preset=preset, settings=values, inputs={},
                            max_runtime_s=1800, meta=meta)
    machine = lr.Machine.from_obj(host.obj())
    plan = lr.plan_local(request, lr.LocalOptions(), machine, definition=deployed, lock=lock)
    ready = {"definition": deployed, "queue": {"jobQueueName": "pai-dev-isaac-lab"},
             "contract": lr.definition_contract(deployed)}
    form = cmd_pipeline.BatchSteps(None, lr.Out("test", True)).form(request, ready, dependencies=[],
                                                                    bucket=OUTPUTS_BUCKET)
    container = deployed["containerProperties"]
    assert plan.image == container["image"]                                          # the same digest
    assert plan.argv[plan.argv.index(plan.image) + 1:] == container["command"] == entry.command
    for item in json.loads(form["envVars"]):                                         # the CLI's envVars
        assert plan.env[item["name"]] == item["value"], item["name"]
    differs = {"PAI_BACKEND", "PAI_RUN_CONTRACT"}                                    # local backend, local records
    settings_envs = {spec["env"] for spec in entry.settings.values()}
    for item in container["environment"]:                                            # the definition's constants
        if item["name"] not in differs and item["name"] not in settings_envs:
            assert plan.env[item["name"]] == item["value"], item["name"]
    assert plan.env["PAI_BACKEND"] == "local"


# ----------------------------------------------------------------------------------------------- credentials

def test_no_edh_token_or_aws_credentials_reach_the_container_by_default(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--yes", "--name", "ppo-local-03")
    assert result.exit_code == 0, result.output
    call = host.popen_calls[0]
    for name in ("PAI_EDH_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        assert name not in call["env"]
        assert name not in call["argv"]
    assert TOKEN not in json.dumps(call)
    assert "--privileged" not in call["argv"] and "--network" not in call["argv"] and "-p" not in call["argv"]


def test_aws_variables_can_be_passed_by_name(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    dataset = f"s3://{DATASETS}/groot-data/pick_place_data/"
    result = invoke(host.obj(settings=settings, client=client, session=FakeSession(method="env")),
                    "gr00t-n17-finetune", "--input", f"dataset={dataset}", "--pass-env", "AWS_ACCESS_KEY_ID",
                    "--pass-env", "AWS_SECRET_ACCESS_KEY", "--yes", "--name", "groot-local-env")
    assert result.exit_code == 0, result.output
    call = host.popen_calls[0]
    assert call["env"]["AWS_ACCESS_KEY_ID"] == "AKIA" + "Q" * 16           # by name, from the caller's environment
    assert call["argv"].count("AWS_ACCESS_KEY_ID") == 1
    assert "AKIA" + "Q" * 16 not in call["argv"]
    assert "PAI_EDH_TOKEN" not in call["env"]
    refused = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--pass-env", "TASK", "--dry-run")
    assert refused.exit_code == 2 and "only AWS_*" in refused.stderr


def test_an_archive_constant_needs_aws_credentials(tmp_path):
    host = FakeHost(tmp_path)
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    settings, client, _ = edh()
    caller = invoke(host.obj(settings=settings, client=client, session=FakeSession(method="sso")),
                    "gr00t-n17-finetune", "--input", f"dataset={dataset}", "--dry-run")
    assert caller.exit_code == 2
    assert "reads from S3" in caller.stderr and "--aws-profile" in caller.stderr
    role = invoke(host.obj(settings=settings, client=client, session=FakeSession(method="iam-role")),
                  "gr00t-n17-finetune", "--input", f"dataset={dataset}", "--dry-run", "--json")
    assert role.exit_code == 0, role.output
    data = doc(role)["data"]
    assert data["needs_aws"] is True and data["aws"] == "machine-role"
    assert data["env"]["GROOT_BASE_MODEL_ARCHIVE_S3_URI"] == ARCHIVE                 # the deployed value


def test_an_s3_input_needs_aws_credentials(tmp_path):
    host = FakeHost(tmp_path)
    no_archives = [definition("gr00t-n17-finetune", [p for p in GROOT_DEF_ENV if "ARCHIVE" not in p[0]
                                                     and "SHA256" not in p[0]], image=IMAGE_GROOT)]
    settings, client, _ = edh(no_archives)
    dataset = f"s3://{DATASETS}/groot-data/pick_place_data/"
    result = invoke(host.obj(settings=settings, client=client), "gr00t-n17-finetune", "--input",
                    f"dataset={dataset}", "--dry-run")
    assert result.exit_code == 2 and "reads from S3" in result.stderr
    local = tmp_path / "data"
    local.mkdir()
    ok = invoke(host.obj(settings=settings, client=client), "gr00t-n17-finetune", "--input", f"dataset={local}",
                "--dry-run", "--json")
    assert ok.exit_code == 0, ok.output
    assert doc(ok)["data"]["needs_aws"] is False and doc(ok)["data"]["aws"] is None


def test_an_entry_without_aws_needs_runs_without_credentials(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--dry-run", "--json")
    assert result.exit_code == 0
    assert doc(result)["data"]["needs_aws"] is False and doc(result)["data"]["aws"] is None


# ----------------------------------------------------------------------------------------------- refusals

def test_no_runtime_exits_2(tmp_path):
    host = FakeHost(tmp_path, runtimes=())
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--dry-run", "--json")
    assert result.exit_code == 2
    error = doc(result)["error"]
    assert error["kind"] == "needs-runtime" and "containers/README.md" in error["hint"]


def test_no_gpu_exits_2(tmp_path):
    host = FakeHost(tmp_path, gpus=0)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--dry-run")
    assert result.exit_code == 2
    assert "no NVIDIA GPU visible through CDI: run pai edh container check" in result.stderr


def test_more_gpus_than_the_machine_has_exits_2(tmp_path):
    host = FakeHost(tmp_path, gpus=1)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--gpus", "2", "--dry-run")
    assert result.exit_code == 2 and "needs 2 GPUs; this machine has 1" in result.stderr


def test_too_little_gpu_memory_exits_2(tmp_path):
    host = FakeHost(tmp_path, memory_mib=23028)                      # a 24 GB card
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client, session=FakeSession()), "gr00t-n17-finetune",
                    "--input", f"dataset={dataset}", "--dry-run")
    assert result.exit_code == 2
    assert "gr00t-n17-finetune needs at least 32 GiB of GPU memory; this machine has 22 GiB." in result.stderr
    ok = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--dry-run")   # 24 GiB minimum
    assert ok.exit_code == 0, ok.output


def test_a_denied_pull_exits_3_with_the_desktop_policy_hint(tmp_path):
    host = FakeHost(tmp_path, present=False)
    settings, client, _ = edh()
    session = FakeSession(method="iam-role", ecr=FakeEcr(denied=True))
    result = invoke(host.obj(settings=settings, client=client, session=session), "isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 3
    error = doc(result)["error"]
    assert error["message"] == lr.PULL_DENIED_MESSAGE
    assert not host.popen_calls


def test_a_missing_image_is_pulled_by_digest_first(tmp_path):
    host = FakeHost(tmp_path, present=False)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client, session=FakeSession()), "isaac-lab-ppo", "--yes",
                    "--name", "ppo-pull-01")
    assert result.exit_code == 0, result.output
    pulls = [c for c in host.calls if "pull" in c["argv"]]
    assert len(pulls) == 1 and pulls[0]["argv"][-1] == IMAGE_ISAAC
    assert "ecr-password" not in json.dumps(pulls[0]["argv"])        # the password stays in the auth file
    assert host.popen_calls[0]["argv"][-2] == IMAGE_ISAAC


def test_the_arena_velocity_evaluation_has_no_local_backend_yet(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "arena-g1-velocity-eval", "--input",
                    f"checkpoint=s3://{OUTPUTS_BUCKET}/edh-runs/isaac-lab-ppo/x/", "--dry-run", "--json")
    assert result.exit_code == 4
    assert doc(result)["error"]["message"] == "arena-g1-velocity-eval has no local backend in the catalog"
    assert "pai edh run arena-g1-velocity-eval" in doc(result)["error"]["hint"]


def test_after_is_refused_for_local_runs(tmp_path):
    host = FakeHost(tmp_path)
    obj = host.obj()
    with click.Context(run_cmd, obj=obj) as ctx:
        with pytest.raises(click.exceptions.Exit) as exited:
            lr.run_entry_locally(ctx, "isaac-lab-ppo", after=["isaac-lab-ppo-261218-091205-0001"], dry_run=True)
    assert exited.value.exit_code == 2


def test_a_run_directory_on_a_system_folder_is_refused(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--out", "/etc", "--dry-run")
    assert result.exit_code == 2 and "host system" in result.stderr


def test_rules_are_checked_against_the_local_gpu_count(tmp_path):
    host = FakeHost(tmp_path, gpus=2, memory_mib=81920)
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client, session=FakeSession()), "gr00t-n17-finetune",
                    "--input", f"dataset={dataset}", "--gpus", "2", "--set", "batch_size=3", "--dry-run")
    assert result.exit_code == 2 and "--batch-size must be divisible by the GPU count." in result.stderr


# ----------------------------------------------------------------------------------------------- contract and constants

def test_no_entrypoint_flag_for_a_run_contract_image(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "gpu-check-gr00t", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert "--entrypoint" not in data["argv"]
    assert json.loads(data["env"]["PAI_RUN_CONTRACT"])["entrypoint"] == ["/bin/bash", "-c"]
    assert data["argv"][-2:] == [IMAGE_GROOT, GPU_SCRIPT]


def test_an_image_without_the_run_contract_gets_the_entrypoint_flag(tmp_path):
    host = FakeHost(tmp_path)
    legacy = [definition("gpu-check-gr00t", [], image=IMAGE_GROOT, command=(GPU_SCRIPT,), run_contract=None)]
    settings, client, _ = edh(legacy)
    result = invoke(host.obj(settings=settings, client=client), "gpu-check-gr00t", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    argv = data["argv"]
    assert argv[argv.index("--entrypoint") + 1] == "/bin/bash"
    assert argv[-3:] == [IMAGE_GROOT, "-c", GPU_SCRIPT]
    assert "PAI_RUN_CONTRACT" not in data["env"] and data["contract"] == "none"
    assert not any(v.endswith(":/pai/run") for v in argv)            # no record folder without the wrapper


def test_constants_come_from_the_deployed_definition(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh(region="eu-central-1")                 # this machine's configuration differs
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--dry-run", "--json")
    assert result.exit_code == 0
    env = doc(result)["data"]["env"]
    assert env["AWS_REGION"] == REGION and env["AWS_DEFAULT_REGION"] == REGION
    assert env["PAI_CATALOG"] == f"v1/1/{_digest('isaac-lab-ppo')[7:19]}"


def test_without_edh_the_catalog_image_and_constants_are_used(tmp_path):
    host = FakeHost(tmp_path)
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    settings = EdhSettings(cluster_id=CLUSTER, endpoint="https://edh.example.com", user=USER, region=REGION)
    store = TokenStore(settings, layers=("env",), environ={})       # not signed in
    client = EdhClient(settings, store=store, transport=FakeTransport([]), sleep=lambda _s: None)
    session = FakeSession(method="sso")
    result = invoke(host.obj(settings=settings, client=client, session=session), "gr00t-n17-finetune", "--input",
                    f"dataset={dataset}", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["image_source"] == "catalog-tag" and data["contract"] == "none"
    assert data["image"] == f"{HOST}/physical-ai/gr00t-training@{DIGEST_BASE}"
    assert ("describe", "physical-ai/gr00t-training") in session.ecr.calls          # the newest n17-<date> tag
    assert data["env"]["AWS_REGION"] == REGION                                     # filled from edh.region
    assert "GROOT_BASE_MODEL_ARCHIVE_S3_URI" not in data["env"]                    # optional group left out
    assert data["needs_aws"] is False
    assert any("not signed in to EDH" in w for w in doc(result)["warnings"])


def test_a_required_constant_group_without_a_deployment_is_refused(tmp_path):
    host = FakeHost(tmp_path)
    lock = make_lock()
    entry = lock["entries"]["gr00t-n17-finetune"]["compiled"]
    entry["constant_groups"]["offline_archives"]["required"] = True
    with pytest.raises(lr.CatalogError) as refused:
        lr.catalog_constants(lr.Entry("gr00t-n17-finetune", lock["entries"]["gr00t-n17-finetune"]),
                             EdhSettings(cluster_id=None, endpoint=None, user=None, region=REGION))
    assert refused.value.code == 4 and "come from the deployment" in refused.value.message
    assert host  # the machine is not needed for this check


def test_rootless_podman_leaves_out_a_memlock_limit_above_the_hard_limit(tmp_path):
    host = FakeHost(tmp_path)
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    settings, client, _ = edh()
    limits = {"memlock": (65536, 65536), "stack": (8388608, -1)}
    result = invoke(host.obj(settings=settings, client=client, session=FakeSession(), getrlimit=limits.get),
                    "gr00t-n17-finetune", "--input", f"dataset={dataset}", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    argv = doc(result)["data"]["argv"]
    assert "memlock=-1:-1" not in argv and "stack=67108864:67108864" in argv
    assert any("memlock" in w and "hard limit" in w for w in doc(result)["warnings"])


def test_mount_source_binds_the_checkout_read_only(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    root = lr.repo_root()
    assert root is not None
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--mount-source", "--dry-run",
                    "--json")
    assert result.exit_code == 0, result.output
    argv = doc(result)["data"]["argv"]
    volumes = [argv[i + 1] for i, a in enumerate(argv) if a == "--volume"]
    assert f"{root.resolve() / 'containers/isaac-lab/batch-train-entrypoint.sh'}:/opt/ml/code/batch-train:ro" in volumes
    assert f"{root.resolve() / 'training'}:/workspace/training:ro" in volumes


# ----------------------------------------------------------------------------------------------- running

def test_a_dry_run_writes_nothing(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--name", "ppo-dry-01", "--dry-run")
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("/usr/bin/podman run --rm --device nvidia.com/gpu=all")
    assert not (host.home / "pai-runs").exists()
    assert not lr.local_record_path("ppo-dry-01").exists()
    assert not host.popen_calls and not [c for c in host.calls if "pull" in c["argv"]]


def test_a_run_records_owner_only_files_and_a_redacted_log(tmp_path):
    host = FakeHost(tmp_path, lines=("starting", f"debug token={TOKEN}", "PAI_GPU_CHECK ok NVIDIA L40S 12.8"))
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--name", "ppo-run-01", "--yes",
                    "--label", "first try")
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == "ppo-run-01"              # the run id alone on stdout
    run_dir = Path(run_dir_of(host, "ppo-run-01"))
    log = (run_dir / "logs" / "container.log").read_text()
    assert "PAI_GPU_CHECK ok" in log and TOKEN not in log
    assert TOKEN not in result.stderr
    record_path = lr.local_record_path("ppo-run-01")
    record = json.loads(record_path.read_text())
    assert record["schema"] == "pai.edh.run/v1" and record["source"]["tool"] == "local"
    assert record["backend"] == {"kind": "local", "runtime": "podman"} and record["label"] == "first try"
    assert record["image"]["uri"] == IMAGE_ISAAC and record["outputs"]["local_dir"] == str(run_dir)
    assert TOKEN not in record_path.read_text()
    status = json.loads((run_dir / "status.json").read_text())
    assert status["state"] == "succeeded" and status["exit_code"] == 0
    for path in (record_path, run_dir / "status.json", run_dir / "logs" / "container.log"):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(run_dir).st_mode) == 0o700
    assert (run_dir / "outputs" / "0").is_dir() and (run_dir / "record").is_dir()


@pytest.mark.parametrize("code,kind", [(1, "exit-code"), (124, "timeout"), (137, "oom"), (64, "run-id-conflict")])
def test_a_failed_container_exits_10_with_its_kind(tmp_path, code, kind):
    host = FakeHost(tmp_path, exit_code=code)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--yes", "--json")
    assert result.exit_code == 10
    error = doc(result)["error"]
    assert error["code"] == "run-failed" and error["kind"] == kind


def test_ctrl_c_stops_the_container_and_exits_130(tmp_path):
    host = FakeHost(tmp_path)
    host.interrupt = True
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo", "--yes", "--name", "ppo-int-01")
    assert result.exit_code == 130
    status = json.loads((Path(run_dir_of(host, "ppo-int-01")) / "status.json").read_text())
    assert status["state"] == "cancelled"


def test_a_confirmation_is_needed_without_a_terminal(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client), "isaac-lab-ppo")
    assert result.exit_code == 2 and "pass --yes" in result.stderr
    assert not host.popen_calls


def _local_consumer_lock() -> dict:
    """The lock plus a team entry that reads a GR00T checkpoint from a local folder."""
    lock = make_lock()
    compiled = copy.deepcopy(GPU_CHECK)
    compiled.update(title="GR00T checkpoint check",
                    inputs={"checkpoint": {"kinds": ["gr00t-checkpoint"], "format": "s3-prefix",
                                           "env": "CHECKPOINT_S3_URI", "required": True, "flag": "--checkpoint",
                                           "require": [{"attribute": "embodiment", "equals": "g1_dex3"}],
                                           "local": {"mount": "/opt/ml/checkpoint", "env": "CHECKPOINT_DIR",
                                                     "unset": ["CHECKPOINT_S3_URI"]}}})
    lock["entries"]["groot-checkpoint-check"] = {"version": 1, "digest": _digest("groot-checkpoint-check"),
                                                 "origin": "overlay", "docs": {"title": compiled["title"]},
                                                 "compiled": dict(compiled, id="groot-checkpoint-check", version=1)}
    return lock


def test_an_earlier_local_run_feeds_a_local_consumer(tmp_path):
    host = FakeHost(tmp_path)
    settings, client, _ = edh()
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    first = invoke(host.obj(settings=settings, client=client, session=FakeSession()), "gr00t-n17-finetune", "--input",
                   f"dataset={dataset}", "--yes", "--name", "groot-producer-01")
    assert first.exit_code == 0, first.output
    lock = _local_consumer_lock()
    entry = lr.find_entry(lock, "groot-checkpoint-check")
    binding = lr.resolve_local_input(lock, entry, "checkpoint", "groot-producer-01", lr.Out("t", True))
    assert binding.local_dir == str(Path(run_dir_of(host, "groot-producer-01")) / "outputs" / "0")
    assert binding.from_run == "groot-producer-01" and binding.kind == "gr00t-checkpoint"
    assert lr.input_env(entry, binding) == [("CHECKPOINT_DIR", "/opt/ml/checkpoint")]
    wrong_kind = lr.find_entry(lock, "gr00t-n17-finetune")           # a dataset input: gr00t runs produce none
    with pytest.raises(lr.CatalogError, match="expects lerobot-dataset"):
        lr.resolve_local_input(lock, wrong_kind, "dataset", "groot-producer-01", lr.Out("t", True))
    with pytest.raises(lr.CatalogError) as refused:
        lr.resolve_local_input(lock, entry, "checkpoint", "no-such-run-01", lr.Out("t", True))
    assert refused.value.code == 2


def test_a_failed_local_run_is_not_bound(tmp_path):
    host = FakeHost(tmp_path, exit_code=1)
    settings, client, _ = edh()
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    first = invoke(host.obj(settings=settings, client=client, session=FakeSession()), "gr00t-n17-finetune", "--input",
                   f"dataset={dataset}", "--yes", "--name", "groot-failed-01")
    assert first.exit_code == 10
    lock = _local_consumer_lock()
    entry = lr.find_entry(lock, "groot-checkpoint-check")
    with pytest.raises(lr.CatalogError, match="did not succeed"):
        lr.resolve_local_input(lock, entry, "checkpoint", "groot-failed-01", lr.Out("t", True))


# ----------------------------------------------------------------------------------------------- units

def test_setting_values_are_typed_and_checked():
    lock = make_lock()
    entry = lr.find_entry(lock, "gr00t-n17-finetune")
    preset, values = lr.resolve_settings(entry, None, {"tune_visual": "true"})
    assert preset == "smoke" and values["tune_visual"] == "1"
    with pytest.raises(lr.CatalogError, match="--tune-visual needs 4 GPUs"):
        lr.check_rules(entry, values, 1)
    for overrides, message in (({"max_steps": "0"}, "at least 1"), ({"embodiment": "h1"}, "one of"),
                               ({"batch_size": True}, "not a boolean"), ({"nope": "1"}, "no setting")):
        with pytest.raises(lr.CatalogError, match=message):
            lr.resolve_settings(entry, None, overrides)
    ppo = lr.find_entry(lock, "isaac-lab-ppo")
    secret = "hf_" + "abcdefghij" * 3
    with pytest.raises(lr.CatalogError, match="looks like a secret") as refused:
        lr.resolve_settings(ppo, None, {"task": secret})
    assert secret not in refused.value.message and secret not in (refused.value.hint or "")   # never echoed
    with pytest.raises(lr.CatalogError, match="does not match"):
        lr.resolve_settings(ppo, None, {"task": "Velocity"})
    assert lr.render_setting("x", "prompt", {"type": "string"}, "a red cube on a table") == "a red cube on a table"
    with pytest.raises(lr.CatalogError, match="looks like a secret"):
        lr.render_setting("x", "prompt", {"type": "string"}, "AKIA" + "Z" * 16)


def test_max_runtime_rules():
    entry = lr.find_entry(make_lock(), "isaac-lab-ppo")
    assert lr.resolve_max_runtime(entry, "smoke") == 1800
    assert lr.resolve_max_runtime(entry, "smoke", "10m") == 600
    with pytest.raises(lr.CatalogError, match="--allow-long"):
        lr.resolve_max_runtime(entry, "smoke", "2h")
    assert lr.resolve_max_runtime(entry, "smoke", "2h", allow_long=True) == 7200
    with pytest.raises(lr.CatalogError, match="above the limit"):
        lr.resolve_max_runtime(entry, "smoke", "9h", allow_long=True)


def test_run_ids_and_meta():
    run_id = lr.new_run_id("isaac-lab-ppo", NOW, lambda rid: False)
    assert run_id.startswith("isaac-lab-ppo-261218-091205-") and lr.RUN_ID_RE.match(run_id)
    longest = lr.new_run_id("a" * 32, NOW, lambda rid: False)
    assert len(longest) == 51 and lr.RUN_ID_RE.match(longest)
    meta = lr.run_meta(preset="smoke", parents=[f"{'b' * 32}-261218-091205-{i:04x}" for i in range(20)],
                       pipeline="p-261218-091205-0001", step="eval", user=USER)
    assert len(lr.meta_json(meta).encode()) <= 1024
    with pytest.raises(lr.CatalogError):
        lr.check_run_id("Not_Valid", "--name")


def test_a_lock_that_needs_a_newer_cli_is_refused():
    lock = make_lock()
    lock["min_cli_version"] = "99.0.0"
    with pytest.raises(lr.CatalogError, match="needs pai 99.0.0 or later") as refused:
        lr.check_lock(lock)
    assert refused.value.code == 2
    with pytest.raises(lr.CatalogError, match="unknown catalog entry"):
        lr.find_entry(make_lock(), "isaac-lab-pp")


def test_an_input_can_be_given_with_set(tmp_path):
    host = FakeHost(tmp_path)
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    settings, client, _ = edh()
    result = invoke(host.obj(settings=settings, client=client, session=FakeSession()), "gr00t-n17-finetune",
                    "--set", f"dataset={dataset}", "--set", "max_steps=20", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    data = doc(result)["data"]
    assert data["env"]["MAX_STEPS"] == "20" and "DATASET_S3_URI" not in data["env"]
    assert f"{os.path.realpath(dataset)}:/opt/ml/input/data/training:ro" in data["argv"]


def test_settings_follow_the_catalog_order_of_the_lock(tmp_path):
    lock = make_lock()
    lock["entries"]["isaac-lab-ppo"]["compiled"]["order"] = {
        "settings": ["task", "num_envs", "max_iterations", "framework"], "presets": ["smoke", "full"]}
    lock["entries"]["isaac-lab-ppo"]["marker"] = "v1/1/0123456789ab"
    entry = lr.find_entry(lock, "isaac-lab-ppo")
    assert list(entry.settings) == ["task", "num_envs", "max_iterations", "framework"]
    assert list(entry.presets) == ["smoke", "full"] and entry.marker == "v1/1/0123456789ab"
    _, values = lr.resolve_settings(entry, None)
    request = lr.RunRequest(entry=entry, run_id="isaac-lab-ppo-order-01", preset="smoke", settings=values, inputs={},
                            max_runtime_s=1800, meta=lr.run_meta(preset="smoke"))
    assert [name for name, _ in request.settings_env()] == ["TASK", "NUM_ENVS", "MAX_ITERATIONS", "FRAMEWORK"]
    lock["entries"]["isaac-lab-ppo"]["compiled"]["derived"] = {"runtime": {"max_runtime_s": 7200, "startup_s": 600},
                                                               "presets": {"smoke": {"max_runtime_s": 1200}}}
    derived = lr.find_entry(lock, "isaac-lab-ppo")
    assert (derived.cap_s, derived.startup_s, lr.resolve_max_runtime(derived, "smoke")) == (7200, 600, 1200)


def test_pai_edh_run_local_reaches_this_module(tmp_path):
    """`pai edh run ENTRY --local` (pai/edh/cmd_run.py) hands the request to local_run."""
    cmd_run = pytest.importorskip("pai.edh.cmd_run")
    if not all(callable(getattr(cmd_run, name, None)) for name in ("register", "local_module")):
        pytest.skip("pai edh run has no local hand-over in this checkout")
    host = FakeHost(tmp_path)
    settings, client, _ = edh()

    @click.group()
    @click.pass_context
    def group(ctx):
        ctx.ensure_object(dict)

    cmd_run.register(group)
    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    result = runner.invoke(group, ["run", "isaac-lab-ppo", "--local", "--dry-run", "--json", "--name",
                                   "ppo-handover-01"], obj=host.obj(settings=settings, client=client))
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["argv"][-2:] == [IMAGE_ISAAC, "batch-train"] and data["env"]["PAI_BACKEND"] == "local"
    assert data["run_id"] == "ppo-handover-01"


def test_team_settings_name_the_run_folder_and_the_lock(tmp_path):
    settings = EdhSettings(cluster_id=CLUSTER, endpoint="https://edh.example.com", user=USER, region=REGION)
    settings.runs = {"localDir": str(tmp_path / "runs"), "outputsBucket": OUTPUTS_BUCKET}
    settings.catalog = json.dumps({"lock": "edh-on-aws/catalog/catalog.lock.json"})
    machine = lr.Machine.from_obj(FakeHost(tmp_path).obj())
    assert lr.runs_base(lr.LocalOptions(), settings, machine) == Path(os.path.realpath(tmp_path / "runs"))
    assert lr.team_outputs_bucket(settings) == OUTPUTS_BUCKET
    assert lr.lock_location(settings, root=tmp_path) == tmp_path / "edh-on-aws/catalog/catalog.lock.json"
    assert lr.runs_base(lr.LocalOptions(out=str(tmp_path / "other")), settings, machine).name == "other"
