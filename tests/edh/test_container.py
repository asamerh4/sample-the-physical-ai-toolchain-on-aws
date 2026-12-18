"""Tests for `pai edh container`: PAI images from Amazon ECR on EDH desktops with rootless Podman (Docker as
fallback) and the NVIDIA Container Toolkit through CDI.

Nothing here runs a container runtime or calls AWS. A fake runner plays podman, docker, nvidia-smi, nvidia-ctk and
xhost (it keeps a small local image store and records every call with its argv, environment and stdin), a fake
boto3 session hands out fake ECR and STS clients, and ``execve`` is replaced by a recorder. The tests check:

* only PAI repositories in Amazon ECR are used, and other registries are refused before AWS or the runtime is called;
* the ECR password reaches the runtime on stdin or in an owner-only temporary auth file, never in argv or output;
* pulls are pinned by digest, and `run` starts the local digest and returns the container's exit code;
* secret-like values never go on a command line, and neither the EDH token nor AWS credential variables reach a
  container unless passed by name;
* both directions of AWS access: an entitled caller pulls; denied, expired and missing credentials are refused;
* GPUs reach a container only through the CDI device ``nvidia.com/gpu=all``;
* the read-only ECR policy that the one-time setup attaches, and that no Region is built in.
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from pai.edh import cmd_container as cc

REPO = Path(__file__).resolve().parents[2]
CONTAINERS = REPO / "edh-on-aws" / "containers"
ACCOUNT = "111122223333"
OTHER_ACCOUNT = "123456789012"
REGION = "eu-west-1"
HOST = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
PASSWORD = "ecr-password-" + "x" * 40
TOKEN = base64.b64encode(f"AWS:{PASSWORD}".encode()).decode()
EDH_TOKEN = "edh_" + "T" * 47
DIGEST_A = "sha256:" + "a1" * 32
DIGEST_B = "sha256:" + "b2" * 32
# Credential-looking values are assembled here, so that no literal key or token sits in the repository.
AWS_KEY_ID = "AKIA" + "Z" * 16
AWS_SECRET = "s3cr3t/" + "Q" * 33
HF_VALUE = "hf_" + "abcdefghij" * 3
RANDOM_LOOKING = "".join(a + b + c for a, b, c in zip("abcdefghij", "QRSTUVWXYZ", "0123456789"))  # 30 distinct


def cli_runner():
    """A CliRunner whose result.stdout is stdout only (Click 8.1 needs mix_stderr=False; 8.2+ separates them)."""
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def make_cli():
    @click.group()
    @click.pass_context
    def edh(ctx):
        ctx.ensure_object(dict)

    cc.register(edh)
    return edh


# ----------------------------------------------------------------------------------------------- AWS fakes

class ClientError(Exception):
    """Shaped like botocore's ClientError (the code in response["Error"]["Code"])."""

    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "refused"}}


class NoCredentialsError(Exception):
    """Named like botocore's NoCredentialsError."""


class EndpointConnectionError(Exception):
    """Named like botocore's EndpointConnectionError."""


class FakeEcr:
    def __init__(self, digest=DIGEST_A, error=None, image_error=None, missing=False, host=HOST):
        self.digest, self.error, self.image_error, self.missing, self.host = digest, error, image_error, missing, host
        self.calls = []

    def get_authorization_token(self):
        self.calls.append(("token",))
        if self.error:
            raise self.error
        return {"authorizationData": [{"authorizationToken": TOKEN, "proxyEndpoint": f"https://{self.host}",
                                       "expiresAt": datetime(2030, 1, 1, 12, tzinfo=timezone.utc)}]}

    def batch_get_image(self, repositoryName, imageIds, acceptedMediaTypes):
        self.calls.append(("image", repositoryName, imageIds[0]))
        assert "application/vnd.oci.image.index.v1+json" in acceptedMediaTypes
        if self.image_error:
            raise self.image_error
        if self.missing:
            return {"images": [], "failures": [{"failureCode": "ImageNotFound", "failureReason": "no such tag"}]}
        return {"images": [{"imageId": {"imageDigest": self.digest, **imageIds[0]}}], "failures": []}


class FakeSts:
    def __init__(self):
        self.calls = 0

    def get_caller_identity(self):
        self.calls += 1
        return {"Account": ACCOUNT}


class FakeSession:
    """A boto3 session: ``method`` is botocore's credential method ("sso", "iam-role" ...); None has none."""

    def __init__(self, ecr=None, method="sso", region_name=None, credentials_error=None):
        self.ecr, self.method, self.region_name = ecr or FakeEcr(), method, region_name
        self.credentials_error = credentials_error
        self.sts = FakeSts()

    def get_credentials(self):
        if self.credentials_error:
            raise self.credentials_error
        return SimpleNamespace(method=self.method) if self.method else None

    def client(self, name):
        return {"ecr": self.ecr, "sts": self.sts}[name]


# ----------------------------------------------------------------------------------------------- runtime fake

def _done(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(argv, rc, out, err)


class FakeRuntime:
    """Plays podman or docker (with a local image store), nvidia-smi, nvidia-ctk and xhost."""

    def __init__(self, kind="podman", gpus=1, cdi=("nvidia.com/gpu=0", "nvidia.com/gpu=all"), pull_rc=0,
                 pull_stderr="", login_rc=0, login_stderr="", info=None):
        self.kind, self.gpus, self.cdi = kind, gpus, cdi
        self.pull_rc, self.pull_stderr = pull_rc, pull_stderr
        self.login_rc, self.login_stderr = login_rc, login_stderr
        self.info = info
        self.calls = []
        self.images = []  # {"id", "names": [host/repo:tag], "digests": [host/repo@sha256:...]}
        self.auth_seen = []

    # -- the local store
    def seed(self, repository="physical-ai/gr00t-training", tags=("latest",), digest=DIGEST_A, host=HOST):
        image = {"id": "sha256:" + digest[-12:] * 5 + digest[-4:], "names": [f"{host}/{repository}:{t}" for t in tags],
                 "digests": [f"{host}/{repository}@{digest}"]}
        self.images.append(image)
        return image

    def _find(self, reference):
        return next((i for i in self.images if reference in i["names"] or reference in i["digests"]), None)

    # -- calls
    def __call__(self, argv, env=None, input=None, **kwargs):
        argv = [str(a) for a in argv]
        call = {"argv": argv, "env": dict(env) if env is not None else None, "input": input, "kwargs": kwargs}
        self.calls.append(call)
        exe = os.path.basename(argv[0])
        if exe == "nvidia-smi":
            return _done(argv, 0, "".join(f"GPU {i}: NVIDIA L40S (UUID: GPU-{i})\n" for i in range(self.gpus)))
        if exe == "nvidia-ctk":
            return _done(argv, 1, "", "no devices") if self.cdi is None else _done(argv, 0, "\n".join(self.cdi) + "\n")
        if exe == "xhost":
            return _done(argv, 0, "non-network local connections being added to access control list\n")
        args = argv[1:]
        if args[:1] == ["--config"]:  # docker --config DIR <command>
            call["config_dir"], args = args[1], args[2:]
        command = args[0]
        if command == "login":
            return _done(argv, self.login_rc, "Login Succeeded!\n" if not self.login_rc else "", self.login_stderr)
        if command == "pull":
            return self._pull(argv, args, call)
        if command == "image" and args[1] == "inspect":
            return _done(argv, 0 if self._find(args[2]) else 125, "[]" if self._find(args[2]) else "", "")
        if command == "tag":
            image = self._find(args[1])
            for other in self.images:
                if args[2] in other["names"]:
                    other["names"].remove(args[2])
            image["names"].append(args[2])
            return _done(argv)
        if command == "images":
            return _done(argv, 0, self._images_output())
        if command == "info":
            return _done(argv, 0, json.dumps(self.info or {}))
        raise AssertionError(f"unexpected runtime call {argv}")

    def _pull(self, argv, args, call):
        if self.kind == "podman":
            assert args[1] == "--authfile"
            authfile, reference = Path(args[2]), args[3]
        else:
            authfile, reference = Path(call["config_dir"]) / "config.json", args[1]
        self.auth_seen.append({"path": authfile, "mode": stat.S_IMODE(authfile.stat().st_mode),
                               "folder_mode": stat.S_IMODE(authfile.parent.stat().st_mode),
                               "content": json.loads(authfile.read_text(encoding="utf-8"))})
        if self.pull_rc:
            return _done(argv, self.pull_rc, "", self.pull_stderr)
        if not self._find(reference):
            self.images.append({"id": "sha256:" + reference[-64:], "names": [], "digests": [reference]})
        return _done(argv, 0, "sha256:" + reference[-64:] + "\n")

    def _images_output(self):
        if self.kind == "podman":
            return json.dumps([{"Id": i["id"][7:], "RepoTags": list(i["names"]) or None, "Names": list(i["names"]),
                                "RepoDigests": list(i["digests"]), "Size": 1_234_567_890, "Created": 1_700_000_000}
                               for i in self.images])
        lines = []
        for image in self.images:
            repo = image["digests"][0].split("@")[0]
            digest = image["digests"][0].split("@")[1]
            tags = [n.rsplit(":", 1)[1] for n in image["names"]] or ["<none>"]
            lines += [json.dumps({"Repository": repo, "Tag": tag, "Digest": digest, "ID": image["id"],
                                  "Size": "1.23GB", "CreatedAt": "2026-01-01 00:00:00 +0000 UTC"}) for tag in tags]
        return "\n".join(lines) + "\n"

    def runtime_calls(self, command=None):
        calls = [c for c in self.calls if os.path.basename(c["argv"][0]) in ("podman", "docker")]
        if command is None:
            return calls
        return [c for c in calls if command in c["argv"][1:4]]


class Execve:
    def __init__(self, code=0):
        self.code, self.calls = code, []

    def __call__(self, argv, env):
        self.calls.append({"argv": list(argv), "env": dict(env)})
        return self.code


def _exe(path: Path) -> None:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def desk(tmp_path):
    """An EDH desktop's surroundings: fake runtime tools on PATH, a private runtime dir, a CDI dir, mounts, and
    no Region from anywhere (each test sets the one it needs)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for exe in ("podman", "nvidia-smi", "nvidia-ctk", "xhost"):
        _exe(bin_dir / exe)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    run_dir.chmod(0o700)
    x11 = tmp_path / "x11"
    x11.mkdir()
    cdi = tmp_path / "cdi"
    cdi.mkdir()
    storage = tmp_path / "local" / "storage"
    storage.mkdir(parents=True)
    storage.chmod(0o700)
    mounts = tmp_path / "mounts"
    mounts.write_text(f"/dev/root / ext4 rw 0 0\nserver.example.com:/export {os.path.realpath(tmp_path)}/home nfs4 rw "
                      "0 0\n", encoding="utf-8")
    environ = {"PATH": str(bin_dir), "HOME": str(tmp_path / "home"), "USER": "jdoe", "XDG_RUNTIME_DIR": str(run_dir),
               "AWS_REGION": REGION, "PAI_EDH_TOKEN": EDH_TOKEN, "AWS_ACCESS_KEY_ID": AWS_KEY_ID,
               "AWS_SECRET_ACCESS_KEY": AWS_SECRET, "AWS_SESSION_TOKEN": "session-" + "S" * 40}
    runtime = FakeRuntime(info={"host": {"security": {"rootless": True}}, "version": {"Version": "4.9.3"},
                                "store": {"graphRoot": str(storage), "graphDriverName": "overlay"}})
    session = FakeSession(region_name=None)
    execve = Execve()
    obj = {"environ": environ, "runner": runtime, "aws_session": session, "imds_region": None, "edh_region": None,
           "settings": None, "execve": execve, "tty": False, "cdi_dirs": (str(cdi),), "mounts_file": str(mounts),
           "x11_dir": str(x11), "uid": os.getuid()}
    return SimpleNamespace(tmp=tmp_path, bin=bin_dir, environ=environ, runtime=runtime, session=session,
                           execve=execve, obj=obj, cdi=cdi, storage=storage, mounts=mounts, x11=x11, run_dir=run_dir)


def invoke(desk, args, input=None):
    return cli_runner().invoke(make_cli(), args, obj=dict(desk.obj), input=input)


def envelope(result):
    doc = json.loads(result.stdout)
    assert doc["schema"] == "pai.edh/v1"
    return doc


def no_secret_in(result, *extra):
    for secret in (PASSWORD, TOKEN, EDH_TOKEN, AWS_SECRET, *extra):
        assert secret not in result.output


# ----------------------------------------------------------------------------------------------- references

@pytest.mark.parametrize("text, expected", [
    ("gr00t-training", ("gr00t-training", "physical-ai/gr00t-training", "latest", None, None)),
    ("gr00t-training:n17", ("gr00t-training", "physical-ai/gr00t-training", "n17", None, None)),
    (f"isaac-lab@{DIGEST_A}", ("isaac-lab", "physical-ai/isaac-lab", None, DIGEST_A, None)),
    ("physical-ai/cosmos3:v1", ("cosmos3", "physical-ai/cosmos3", "v1", None, None)),
    (f"{HOST}/physical-ai/isaac-lab:latest", ("isaac-lab", "physical-ai/isaac-lab", "latest", None, HOST)),
])
def test_image_references(text, expected):
    ref = cc.parse_image_ref(text)
    assert (ref.name, ref.repository, ref.tag, ref.digest, ref.registry) == expected


@pytest.mark.parametrize("text", [
    "docker.io/library/ubuntu:24.04", "nvcr.io/nvidia/pytorch:25.04-py3", "public.ecr.aws/docker/library/ubuntu",
    "ghcr.io/org/tool:1", "localhost/isaac-lab", f"{HOST}:443/physical-ai/isaac-lab", "library/ubuntu",
    "other-team/tool:1", f"{HOST}/other-team/tool:1", "physical-ai/a/b", "Gr00t", "-rf", "--privileged",
    "gr00t-training@sha256:12", f"isaac-lab:v1@{DIGEST_A}", "isaac-lab:-x", "", "isaac lab",
])
def test_references_outside_the_pai_repositories_are_refused(text):
    with pytest.raises(cc.ContainerError) as err:
        cc.parse_image_ref(text)
    assert err.value.code == 2


def test_another_registry_is_refused_before_aws_or_the_runtime_is_called(desk):
    result = invoke(desk, ["container", "pull", "nvcr.io/nvidia/pytorch:25.04-py3"])
    assert result.exit_code == 2 and "not a PAI image in Amazon ECR" in result.output
    assert desk.session.ecr.calls == [] and desk.runtime.runtime_calls() == []


# ----------------------------------------------------------------------------------------------- runtime choice

def test_podman_is_preferred_and_docker_is_the_fallback(desk):
    _exe(desk.bin / "docker")
    assert cc.find_runtime(None, desk.environ).name == "podman"
    assert cc.find_runtime(None, dict(desk.environ, PAI_CONTAINER_RUNTIME="docker")).name == "docker"
    assert cc.find_runtime("docker", desk.environ).name == "docker"
    (desk.bin / "podman").unlink()
    assert cc.find_runtime(None, desk.environ).name == "docker"
    with pytest.raises(cc.ContainerError) as err:
        cc.find_runtime(None, dict(desk.environ, PAI_CONTAINER_RUNTIME="apptainer"))
    assert err.value.code == 2


def test_without_a_runtime_the_hint_points_to_the_desktop_setup(desk):
    (desk.bin / "podman").unlink()
    result = invoke(desk, ["container", "pull", "isaac-lab", "--json"])
    assert result.exit_code == 2
    error = envelope(result)["error"]
    assert "neither podman nor docker" in error["message"] and "edh-on-aws/containers/README.md" in error["hint"]
    assert desk.session.ecr.calls == []


# ----------------------------------------------------------------------------------------------- login

def test_login_hands_the_password_to_podman_on_stdin_only(desk):
    result = invoke(desk, ["container", "login", "--json"])
    assert result.exit_code == 0, result.output
    (call,) = desk.runtime.runtime_calls("login")
    assert call["argv"][1:] == ["login", "--username", "AWS", "--password-stdin", HOST]
    assert call["input"] == PASSWORD + "\n"
    assert all(PASSWORD not in a and TOKEN not in a for a in call["argv"])
    assert "PAI_EDH_TOKEN" not in call["env"] and "AWS_SECRET_ACCESS_KEY" not in call["env"]
    data = envelope(result)["data"]
    assert data == {"registry": HOST, "runtime": "podman", "expires_at": "2030-01-01T12:00:00Z", "credentials": "caller",
                    "stored_in": f"{desk.run_dir}/containers/auth.json"}
    no_secret_in(result)


def test_login_with_docker_warns_where_docker_keeps_the_login(desk):
    (desk.bin / "podman").unlink()
    _exe(desk.bin / "docker")
    result = invoke(desk, ["container", "login"])
    assert result.exit_code == 0, result.output
    assert "Logged in to " + HOST + " with docker" in result.stdout
    assert "Docker keeps this login in" in result.stderr and ".docker/config.json" in result.stderr


def test_a_failed_login_never_shows_the_password(desk):
    desk.obj["runner"] = FakeRuntime(login_rc=1, login_stderr=f"Error: authenticating creds for {HOST}: {PASSWORD}")
    result = invoke(desk, ["container", "login"])
    assert result.exit_code == 5 and "podman login failed" in result.output
    no_secret_in(result)


def test_login_on_a_desktop_uses_its_instance_role(desk):
    desk.obj["aws_session"] = FakeSession(method="iam-role")
    result = invoke(desk, ["container", "login"])
    assert result.exit_code == 0 and "this machine's instance role" in result.stdout


# ----------------------------------------------------------------------------------------------- pull

def test_pull_resolves_the_tag_and_pulls_its_digest_with_an_owner_only_auth_file(desk):
    result = invoke(desk, ["container", "pull", "gr00t-training:latest", "--json"])
    assert result.exit_code == 0, result.output
    data = envelope(result)["data"]
    pinned = f"{HOST}/physical-ai/gr00t-training@{DIGEST_A}"
    assert data["status"] == "pulled" and data["digest"] == DIGEST_A and data["reference"] == pinned
    assert data["tag_reference"] == f"{HOST}/physical-ai/gr00t-training:latest" and data["credentials"] == "caller"
    assert desk.session.ecr.calls == [("token",), ("image", "physical-ai/gr00t-training", {"imageTag": "latest"})]
    (pull,) = desk.runtime.runtime_calls("pull")
    assert pull["argv"][1:3] == ["pull", "--authfile"] and pull["argv"][4] == pinned
    assert all(PASSWORD not in a and TOKEN not in a for a in pull["argv"])
    assert "PAI_EDH_TOKEN" not in pull["env"] and "AWS_ACCESS_KEY_ID" not in pull["env"]
    (seen,) = desk.runtime.auth_seen
    assert seen["mode"] == 0o600 and seen["folder_mode"] == 0o700
    assert seen["content"] == {"auths": {HOST: {"auth": TOKEN}}}
    assert str(seen["path"]).startswith(str(desk.run_dir)), "the auth file lives in the private runtime dir"
    assert not seen["path"].exists() and not seen["path"].parent.exists(), "the auth file is removed after the pull"
    (tag,) = desk.runtime.runtime_calls("tag")
    assert tag["argv"][2:] == [pinned, f"{HOST}/physical-ai/gr00t-training:latest"]
    no_secret_in(result)


def test_pulling_the_same_digest_again_downloads_nothing(desk):
    assert invoke(desk, ["container", "pull", "gr00t-training"]).exit_code == 0
    result = invoke(desk, ["container", "pull", "gr00t-training", "--json"])
    assert envelope(result)["data"]["status"] == "present"
    assert len(desk.runtime.runtime_calls("pull")) == 1 and len(desk.runtime.runtime_calls("tag")) == 2


def test_a_moved_tag_pulls_the_new_digest_and_keeps_the_old_image(desk):
    assert invoke(desk, ["container", "pull", "gr00t-training"]).exit_code == 0
    desk.session.ecr.digest = DIGEST_B
    result = invoke(desk, ["container", "pull", "gr00t-training", "--json"])
    assert envelope(result)["data"]["digest"] == DIGEST_B
    digests = sorted(d for image in desk.runtime.images for d in image["digests"])
    assert digests == [f"{HOST}/physical-ai/gr00t-training@{DIGEST_A}", f"{HOST}/physical-ai/gr00t-training@{DIGEST_B}"]
    tagged = [i for i in desk.runtime.images if f"{HOST}/physical-ai/gr00t-training:latest" in i["names"]]
    assert [i["digests"] for i in tagged] == [[f"{HOST}/physical-ai/gr00t-training@{DIGEST_B}"]]


def test_pull_by_digest_pins_exactly_that_digest_and_tags_nothing(desk):
    result = invoke(desk, ["container", "pull", f"isaac-lab@{DIGEST_A}", "--json"])
    assert result.exit_code == 0, result.output
    assert desk.session.ecr.calls[-1] == ("image", "physical-ai/isaac-lab", {"imageDigest": DIGEST_A})
    assert envelope(result)["data"]["tag_reference"] is None and desk.runtime.runtime_calls("tag") == []


def test_pull_with_docker_uses_a_temporary_config_folder(desk):
    (desk.bin / "podman").unlink()
    _exe(desk.bin / "docker")
    desk.obj["runner"] = runtime = FakeRuntime(kind="docker")
    result = invoke(desk, ["container", "pull", "isaac-lab:v1"])
    assert result.exit_code == 0, result.output
    (pull,) = runtime.runtime_calls("pull")
    assert pull["argv"][1] == "--config" and pull["argv"][3:] == ["pull", f"{HOST}/physical-ai/isaac-lab@{DIGEST_A}"]
    assert runtime.auth_seen[0]["mode"] == 0o600 and not Path(pull["config_dir"]).exists()
    assert "capture_output" not in pull["kwargs"] and pull["kwargs"].get("stdout") is not None, \
        "in text mode the runtime's own progress is kept off stdout"


@pytest.mark.parametrize("session, code, words", [
    (FakeSession(ecr=FakeEcr(error=ClientError("AccessDeniedException"))), 3, "ecr:GetAuthorizationToken"),
    (FakeSession(ecr=FakeEcr(error=ClientError("AccessDeniedException")), method="iam-role"), 3,
     "one-time setup"),
    (FakeSession(ecr=FakeEcr(error=ClientError("ExpiredTokenException"))), 3, "no usable AWS credentials"),
    (FakeSession(method=None), 3, "no AWS credentials found"),
    (FakeSession(credentials_error=NoCredentialsError()), 3, "no usable AWS credentials"),
    (FakeSession(ecr=FakeEcr(image_error=ClientError("RepositoryNotFoundException"))), 4, "RepositoryNotFound"),
    (FakeSession(ecr=FakeEcr(missing=True)), 4, "not in ECR"),
    (FakeSession(ecr=FakeEcr(error=EndpointConnectionError())), 7, "cannot reach the AWS endpoint"),
])
def test_pull_refusals_map_to_exit_codes_and_pull_nothing(desk, session, code, words):
    desk.obj["aws_session"] = session
    result = invoke(desk, ["container", "pull", "gr00t-training", "--json"])
    assert result.exit_code == code, result.output
    error = envelope(result)["error"]
    assert words in error["message"] + error.get("hint", "")
    assert desk.runtime.runtime_calls("pull") == []


def test_the_desktop_role_hint_names_the_policy_command(desk):
    desk.obj["aws_session"] = FakeSession(ecr=FakeEcr(error=ClientError("AccessDenied")), method="iam-role")
    error = envelope(invoke(desk, ["container", "pull", "gr00t-training", "--json"]))["error"]
    assert "pai edh container policy" in error["hint"] and "operator" not in error["hint"]


def test_a_registry_of_another_account_is_refused(desk):
    other = f"{OTHER_ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/physical-ai/isaac-lab:latest"
    result = invoke(desk, ["container", "pull", other])
    assert result.exit_code == 2 and "not this account's registry" in result.output
    assert desk.runtime.runtime_calls("pull") == [] and ("image", "physical-ai/isaac-lab",
                                                         {"imageTag": "latest"}) not in desk.session.ecr.calls


@pytest.mark.parametrize("stderr, words", [
    ("Error: writing blob: overlay is not supported over nfs", "local disk"),
    ("Error: potentially insufficient UIDs or GIDs available in user namespace", "/etc/subuid"),
    ("Error: initializing source: reading manifest: unauthorized", "ECR permissions"),
])
def test_a_failed_pull_explains_the_cause_and_removes_the_auth_file(desk, stderr, words):
    desk.obj["runner"] = runtime = FakeRuntime(pull_rc=125, pull_stderr=stderr + f" ({PASSWORD})")
    result = invoke(desk, ["container", "pull", "gr00t-training", "--json"])
    assert result.exit_code == 5
    error = envelope(result)["error"]
    assert "podman pull failed with exit code 125" in error["message"] and words in error["hint"]
    assert not runtime.auth_seen[0]["path"].exists()
    no_secret_in(result)


# ----------------------------------------------------------------------------------------------- Region

def _env(obj):
    return cc._Env(SimpleNamespace(obj=obj))


def test_the_region_comes_from_the_caller_or_the_environment_never_from_the_code():
    base = {"environ": {}, "imds_region": None, "edh_region": None, "settings": None,
            "aws_session": FakeSession(region_name=None)}
    with pytest.raises(cc.ContainerError) as err:
        _env(base).region(None)
    assert err.value.code == 2 and "--region" in err.value.hint
    order = [("aws_session", FakeSession(region_name="eu-south-1"), "eu-south-1"),
             ("settings", SimpleNamespace(region="eu-north-1", aws_profile=None), "eu-north-1"),
             ("imds_region", "ap-south-2", "ap-south-2"),
             ("environ", {"AWS_DEFAULT_REGION": "ca-central-1"}, "ca-central-1"),
             ("environ", {"AWS_DEFAULT_REGION": "ca-central-1", "AWS_REGION": "sa-east-1"}, "sa-east-1"),
             ("edh_region", "eu-central-2", "eu-central-2")]
    obj = dict(base)
    for key, value, expected in order:  # each source wins over the ones before it
        obj[key] = value
        assert _env(obj).region(None) == expected
    ref = cc.parse_image_ref(f"{ACCOUNT}.dkr.ecr.ap-southeast-2.amazonaws.com/physical-ai/isaac-lab")
    assert _env(obj).region(None, ref) == "ap-southeast-2"
    assert _env(obj).region("me-central-1") == "me-central-1"
    with pytest.raises(cc.ContainerError):
        _env(obj).region("eu-west-3", ref)
    with pytest.raises(cc.ContainerError):
        _env(obj).region("west")


def test_the_module_has_no_built_in_region():
    source = Path(cc.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\b(?:us|eu|ap|sa|ca|me|af|il|mx|cn)-(?:gov-)?[a-z]+-\d\b", source)


def test_pull_without_any_region_stops_before_aws(desk):
    del desk.environ["AWS_REGION"]
    result = invoke(desk, ["container", "pull", "gr00t-training", "--json"])
    assert result.exit_code == 2 and "cannot tell the AWS Region" in envelope(result)["error"]["message"]
    assert desk.session.ecr.calls == []


def test_imds_is_asked_with_a_session_token_and_without_proxies(monkeypatch):
    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append((request.get_method(), request.full_url, dict(request.header_items())))
            body = b"session" if request.get_method() == "PUT" else REGION.encode()
            return SimpleNamespace(read=lambda: body)

    def build_opener(*handlers):
        assert any(isinstance(h, cc.urllib.request.ProxyHandler) and h.proxies == {} for h in handlers)
        return Opener()

    monkeypatch.setattr(cc.sys, "platform", "linux")
    monkeypatch.setattr(cc.urllib.request, "build_opener", build_opener)
    assert cc.imds_region() == REGION
    assert seen[0][0] == "PUT" and seen[1][2].get("X-aws-ec2-metadata-token") == "session"
    monkeypatch.setattr(cc.sys, "platform", "darwin")
    assert cc.imds_region() is None


# ----------------------------------------------------------------------------------------------- run

def test_run_plan_pins_the_local_digest_and_passes_the_gpus_through_cdi(desk):
    desk.runtime.seed()
    desk.environ["HF_TOKEN"] = HF_VALUE
    result = invoke(desk, ["container", "run", "gr00t-training", "--env", "MAX_STEPS=10", "--env", "HF_TOKEN",
                           "-v", f"{desk.tmp}:/data:ro", "--dry-run", "--json", "--", "python3", "-c", "import torch"])
    assert result.exit_code == 0, result.output
    plan = envelope(result)["data"]
    assert plan["argv"][1:] == ["run", "--rm", "--device", "nvidia.com/gpu=all", "--env", "MAX_STEPS=10",
                                "--env", "HF_TOKEN", "--volume", f"{desk.tmp}:/data:ro",
                                f"{HOST}/physical-ai/gr00t-training@{DIGEST_A}", "python3", "-c", "import torch"]
    assert plan["env_names"] == ["HF_TOKEN"] and plan["gpus"] == 1 and plan["pulled"] is None
    assert desk.execve.calls == [] and desk.session.ecr.calls == []
    no_secret_in(result, HF_VALUE)


@pytest.mark.parametrize("item", [
    "HF_TOKEN=abc", "DB_PASSWORD=x", "API_KEY=x", "AWS_SECRET_ACCESS_KEY=x", f"MODEL={HF_VALUE}",
    f"ID={AWS_KEY_ID}", f"BLOB={RANDOM_LOOKING}", "PAI_EDH_TOKEN", f"X={EDH_TOKEN}",
    "1BAD=x", "A=line\nbreak",
])
def test_run_refuses_secrets_and_bad_names_on_the_command_line(desk, item):
    desk.runtime.seed()
    result = invoke(desk, ["container", "run", "gr00t-training", "--env", item, "--dry-run"])
    assert result.exit_code == 2, result.output
    assert desk.execve.calls == []
    no_secret_in(result, HF_VALUE, AWS_KEY_ID)


def test_run_passes_a_variable_by_name_only_when_it_is_set(desk):
    desk.runtime.seed()
    result = invoke(desk, ["container", "run", "gr00t-training", "--env", "HF_TOKEN", "--dry-run"])
    assert result.exit_code == 2 and "HF_TOKEN is not set in your environment" in result.output


def test_run_executes_the_runtime_and_returns_the_containers_exit_code(desk):
    desk.runtime.seed()
    desk.obj["execve"] = execve = Execve(code=3)
    result = invoke(desk, ["container", "run", "gr00t-training", "--env", "A=1", "--", "false"])
    assert result.exit_code == 3
    (call,) = execve.calls
    assert call["argv"][:3] == [str(desk.bin / "podman"), "run", "--rm"]
    assert call["argv"][-2:] == [f"{HOST}/physical-ai/gr00t-training@{DIGEST_A}", "false"]
    for name in ("PAI_EDH_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        assert name not in call["env"], f"{name} must not reach the runtime"
    assert call["env"]["XDG_RUNTIME_DIR"] == str(desk.run_dir) and call["env"]["HOME"] == desk.environ["HOME"]
    assert "1 GPU(s)" in result.stderr


def test_aws_credential_variables_reach_a_container_only_by_name(desk):
    desk.runtime.seed()
    result = invoke(desk, ["container", "run", "gr00t-training", "--env", "AWS_ACCESS_KEY_ID",
                           "--env", "AWS_SECRET_ACCESS_KEY", "--", "aws", "sts", "get-caller-identity"])
    assert result.exit_code == 0, result.output
    (call,) = desk.execve.calls
    assert call["env"]["AWS_ACCESS_KEY_ID"] == AWS_KEY_ID and call["env"]["AWS_SECRET_ACCESS_KEY"] == AWS_SECRET
    assert "AWS_SESSION_TOKEN" not in call["env"] and "PAI_EDH_TOKEN" not in call["env"]
    assert all(AWS_SECRET not in a and AWS_KEY_ID not in a for a in call["argv"])


def test_run_without_the_image_points_to_pull(desk):
    result = invoke(desk, ["container", "run", "gr00t-training", "--json", "--dry-run"])
    assert result.exit_code == 4
    assert "pai edh container pull gr00t-training:latest" in envelope(result)["error"]["hint"]
    assert desk.session.ecr.calls == [], "run looks only at the local store unless --pull is given"


def test_run_pull_fetches_a_missing_image_then_runs_its_digest(desk):
    result = invoke(desk, ["container", "run", "--pull", "isaac-lab:v1", "--", "nvidia-smi", "-L"])
    assert result.exit_code == 0, result.output
    assert len(desk.runtime.runtime_calls("pull")) == 1
    (call,) = desk.execve.calls
    assert call["argv"][-3:] == [f"{HOST}/physical-ai/isaac-lab@{DIGEST_A}", "nvidia-smi", "-L"]


def test_run_pull_with_dry_run_downloads_nothing(desk):
    result = invoke(desk, ["container", "run", "--pull", "isaac-lab:v1", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    plan = envelope(result)["data"]
    assert plan["pulled"] == {"status": "would pull", "reference": f"{HOST}/physical-ai/isaac-lab@{DIGEST_A}"}
    assert desk.runtime.runtime_calls("pull") == [] and desk.execve.calls == []


def test_run_gpu_modes(desk):
    desk.runtime.seed()
    plan = envelope(invoke(desk, ["container", "run", "gr00t-training", "--dry-run", "--json"]))["data"]
    assert ["--device", "nvidia.com/gpu=all"] == plan["argv"][3:5]

    desk.obj["runner"] = runtime = FakeRuntime(cdi=("nvidia.com/gpu=0",))
    runtime.seed()
    result = invoke(desk, ["container", "run", "gr00t-training", "--dry-run", "--json"])
    doc = envelope(result)
    assert "--device" not in doc["data"]["argv"] and any("GPUs are not passed" in w for w in doc["warnings"])
    result = invoke(desk, ["container", "run", "--gpu", "on", "gr00t-training", "--dry-run", "--json"])
    assert result.exit_code == 2 and "nvidia-ctk cdi generate" in envelope(result)["error"]["hint"]

    desk.obj["runner"] = runtime = FakeRuntime(gpus=0)
    runtime.seed()
    assert invoke(desk, ["container", "run", "--gpu", "on", "gr00t-training", "--dry-run"]).exit_code == 2
    plan = envelope(invoke(desk, ["container", "run", "gr00t-training", "--dry-run", "--json"]))["data"]
    assert "--device" not in plan["argv"] and plan["gpus"] == 0

    desk.obj["runner"] = runtime = FakeRuntime(gpus=4)
    runtime.seed()
    plan = envelope(invoke(desk, ["container", "run", "--gpu", "off", "gr00t-training", "--dry-run", "--json"]))["data"]
    assert "--device" not in plan["argv"]
    assert not [c for c in runtime.calls if c["argv"][0].endswith(("nvidia-smi", "nvidia-ctk"))]


def test_the_cdi_specification_files_are_read_without_nvidia_ctk(desk):
    (desk.bin / "nvidia-ctk").unlink()
    (desk.cdi / "nvidia.yaml").write_text(
        "---\ncdiVersion: 0.5.0\ncontainerEdits:\n  hooks:\n  - hookName: createContainer\n    path: /usr/bin/nvidia-ctk\n"
        "devices:\n- containerEdits:\n    deviceNodes:\n    - path: /dev/nvidia0\n  name: \"0\"\n"
        "- containerEdits:\n    deviceNodes:\n    - path: /dev/nvidia0\n  name: all\nkind: nvidia.com/gpu\n",
        encoding="utf-8")
    assert cc.cdi_devices(desk.environ, spec_dirs=(str(desk.cdi),)) == {"nvidia.com/gpu=0", "nvidia.com/gpu=all"}
    desk.runtime.seed()
    plan = envelope(invoke(desk, ["container", "run", "gr00t-training", "--dry-run", "--json"]))["data"]
    assert "nvidia.com/gpu=all" in plan["argv"]


@pytest.mark.parametrize("spec", ["/", "/proc", "/sys/fs", "/dev", "relative/path", "/does/not/exist", "{tmp}:data",
                                  "{tmp}:/data:rw,z", "{tmp}:/data:shared", "{tmp}:/a:ro:extra"])
def test_run_refuses_unsafe_or_malformed_mounts(desk, spec):
    desk.runtime.seed()
    result = invoke(desk, ["container", "run", "gr00t-training", "-v", spec.format(tmp=desk.tmp), "--dry-run"])
    assert result.exit_code == 2, result.output


def test_run_refuses_the_runtime_socket(desk):
    desk.runtime.seed()
    sock = desk.tmp / "podman.sock"
    sock.write_text("", encoding="utf-8")
    result = invoke(desk, ["container", "run", "gr00t-training", "-v", f"{sock}:/run/podman.sock", "--dry-run"])
    assert result.exit_code == 2 and "container runtime" in result.output


@pytest.mark.parametrize("spec", ["/etc", "/etc:/host-etc", "/var/run:/var/run", "/var:/host-var", "/tmp/../etc"])
def test_run_refuses_host_system_folders_and_their_parents(desk, spec):
    desk.runtime.seed()
    result = invoke(desk, ["container", "run", "gr00t-training", "-v", spec, "--dry-run"])
    assert result.exit_code == 2 and "host system or the container runtime" in result.output, result.output


@pytest.mark.parametrize("socket", ["docker.sock", "podman/podman.sock", "containerd/containerd.sock"])
def test_run_refuses_a_folder_that_holds_a_runtime_socket(desk, socket):
    desk.runtime.seed()
    folder = desk.tmp / "runtime"
    (folder / socket).parent.mkdir(parents=True, exist_ok=True)
    (folder / socket).write_text("", encoding="utf-8")
    result = invoke(desk, ["container", "run", "gr00t-training", "-v", f"{folder}:/host-run", "--dry-run"])
    assert result.exit_code == 2 and "container runtime" in result.output


def test_run_refuses_the_users_runtime_folder(desk, monkeypatch):
    desk.runtime.seed()
    runtime_dir = desk.tmp / "xdg-runtime"
    (runtime_dir / "containers").mkdir(parents=True)  # Podman keeps its registry login here
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    for spec in (f"{runtime_dir}:/r", f"{runtime_dir / 'containers'}:/c"):
        result = invoke(desk, ["container", "run", "gr00t-training", "-v", spec, "--dry-run"])
        assert result.exit_code == 2 and "container runtime" in result.output, spec


@pytest.mark.parametrize("path, refused", [
    ("/run", True), ("/run/user/1000", True), ("/run/docker.sock", True), ("/var", True), ("/var/lib/docker", True),
    ("/var/lib/containers/storage", True), ("/etc/ssl", True), ("/", True),
    ("/data/home/jdoe/work", False), ("/fsx/datasets", False), ("/var/tmp/jdoe-scratch", False),
])
def test_host_mount_rules(path, refused):
    from pai.edh import cmd_container

    assert cmd_container.host_mount_problem(path, environ={}) is refused


@pytest.mark.parametrize("args", [["--workdir", "work"], ["--name", "-bad"], ["--user", "root;id"],
                                  ["--shm-size", "lots"], ["--entrypoint", "sh -c"], ["--userns", "host"]])
def test_run_validates_its_options(desk, args):
    desk.runtime.seed()
    assert invoke(desk, ["container", "run", "gr00t-training", *args, "--dry-run"]).exit_code == 2


def test_run_never_adds_privileges_or_published_ports(desk):
    desk.runtime.seed()
    desk.obj["tty"] = True
    plan = envelope(invoke(desk, ["container", "run", "gr00t-training", "--network", "none", "--ipc", "host",
                                  "--shm-size", "8G", "--user", "1000:1000", "--userns", "keep-id", "--workdir", "/w",
                                  "--name", "train-1", "--entrypoint", "", "--dry-run", "--json", "--", "x"]))["data"]
    argv = plan["argv"]
    assert argv[1:4] == ["run", "--rm", "-it"]
    for flag in ("--privileged", "-p", "--publish", "--publish-all", "-P", "--cap-add", "--security-opt", "--pid",
                 "--env-host"):
        assert flag not in argv
    assert ["--shm-size", "8g"] == argv[argv.index("--shm-size"):argv.index("--shm-size") + 2]
    assert ["--entrypoint", ""] == argv[argv.index("--entrypoint"):argv.index("--entrypoint") + 2]


def test_run_states_who_can_reach_a_container_on_the_host_network(desk):
    desk.runtime.seed()
    result = invoke(desk, ["container", "run", "gr00t-training", "--network", "host", "--dry-run", "--json"])
    doc = envelope(result)
    assert ["--network", "host"] == doc["data"]["argv"][5:7]
    assert any("security group" in w for w in doc["warnings"])
    plain = invoke(desk, ["container", "run", "gr00t-training", "--dry-run", "--json"])
    assert not any("security group" in w for w in envelope(plain)["warnings"])


def test_run_gui_passes_the_display_and_allows_only_the_own_user(desk):
    desk.runtime.seed()
    desk.environ["DISPLAY"] = ":1"
    plan = envelope(invoke(desk, ["container", "run", "gr00t-training", "--gui", "--dry-run", "--json"]))["data"]
    assert plan["xhost"] == "+SI:localuser:jdoe" and "DISPLAY" in plan["env_names"]
    assert f"{desk.x11}:/tmp/.X11-unix:ro" in plan["argv"]
    result = invoke(desk, ["container", "run", "gr00t-training", "--gui", "--", "isaac-sim"])
    assert result.exit_code == 0, result.output
    (xhost,) = [c for c in desk.runtime.calls if c["argv"][0].endswith("xhost")]
    assert xhost["argv"][1:] == ["+SI:localuser:jdoe"]
    del desk.environ["DISPLAY"]
    assert invoke(desk, ["container", "run", "gr00t-training", "--gui", "--dry-run"]).exit_code == 2


def test_run_json_needs_dry_run(desk):
    desk.runtime.seed()
    assert invoke(desk, ["container", "run", "gr00t-training", "--json"]).exit_code == 2
    assert desk.execve.calls == []


def test_run_refuses_a_name_that_several_registries_hold(desk):
    desk.runtime.seed()
    desk.runtime.seed(host=f"{OTHER_ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com")
    result = invoke(desk, ["container", "run", "gr00t-training", "--dry-run"])
    assert result.exit_code == 2 and "from 2 registries" in result.output
    full = f"{HOST}/physical-ai/gr00t-training:latest"
    assert invoke(desk, ["container", "run", full, "--dry-run"]).exit_code == 0


def test_run_with_docker_warns_that_its_daemon_runs_as_root(desk):
    (desk.bin / "podman").unlink()
    _exe(desk.bin / "docker")
    desk.obj["runner"] = runtime = FakeRuntime(kind="docker")
    runtime.seed()
    doc = envelope(invoke(desk, ["container", "run", "gr00t-training", "--dry-run", "--json"]))
    assert doc["data"]["runtime"] == "docker" and any("runs as root" in w for w in doc["warnings"])
    assert doc["data"]["reference"] == f"{HOST}/physical-ai/gr00t-training@{DIGEST_A}"


# ----------------------------------------------------------------------------------------------- list

def test_list_shows_only_pai_images_from_ecr(desk):
    desk.runtime.seed(tags=("latest", "n17"))
    desk.runtime.seed(repository="physical-ai/isaac-lab", tags=("v1",), digest=DIGEST_B)
    desk.runtime.images.append({"id": "sha256:" + "c3" * 32, "names": ["docker.io/library/ubuntu:24.04"],
                                "digests": ["docker.io/library/ubuntu@sha256:" + "c3" * 32]})
    desk.runtime.seed(repository="other-team/tool", tags=("1",), digest="sha256:" + "d4" * 32)
    result = invoke(desk, ["container", "list", "--json"])
    assert result.exit_code == 0, result.output
    rows = envelope(result)["data"]["images"]
    assert {(r["name"], tuple(r["tags"]), tuple(r["digests"])) for r in rows} == {
        ("gr00t-training", ("latest", "n17"), (DIGEST_A,)), ("isaac-lab", ("v1",), (DIGEST_B,))}
    assert {r["size"] for r in rows} == {"1.2 GB"}
    text = invoke(desk, ["container", "list"])
    assert "gr00t-training" in text.stdout and "ubuntu" not in text.stdout and "other-team" not in text.stdout


def test_list_with_docker_and_an_empty_store(desk):
    (desk.bin / "podman").unlink()
    _exe(desk.bin / "docker")
    desk.obj["runner"] = runtime = FakeRuntime(kind="docker")
    assert "No PAI images on this desktop yet" in invoke(desk, ["container", "list"]).stdout
    runtime.seed(tags=("latest",))
    rows = envelope(invoke(desk, ["container", "list", "--json"]))["data"]["images"]
    assert [(r["name"], r["tags"], r["digests"]) for r in rows] == [("gr00t-training", ["latest"], [DIGEST_A])]


# ----------------------------------------------------------------------------------------------- check

def test_check_passes_on_a_ready_desktop(desk):
    result = invoke(desk, ["container", "check", "--json"])
    assert result.exit_code == 0, result.output
    doc = envelope(result)
    assert doc["ok"] is True and doc["error"] is None
    assert {c["id"]: c["status"] for c in doc["data"]["checks"]} == {
        "runtime": "pass", "storage": "pass", "gpu": "pass", "cdi": "pass", "aws": "pass"}


def test_check_fails_for_storage_on_the_shared_home_and_a_missing_cdi_specification(desk):
    shared = desk.tmp / "home" / ".local" / "share" / "containers" / "storage"
    desk.obj["runner"] = FakeRuntime(cdi=(), info={"host": {"security": {"rootless": True}},
                                                   "store": {"graphRoot": str(shared), "graphDriverName": "overlay"}})
    result = invoke(desk, ["container", "check", "--json"])
    assert result.exit_code == 9
    doc = envelope(result)
    assert doc["ok"] is False and doc["error"]["code"] == "checks-failed" and doc["error"]["exit"] == 9
    checks = {c["id"]: c for c in doc["data"]["checks"]}
    assert checks["storage"]["status"] == "fail" and "nfs4" in checks["storage"]["message"]
    assert "rootless_storage_path" in checks["storage"]["hint"]
    assert checks["cdi"]["status"] == "fail" and "nvidia-ctk cdi generate" in checks["cdi"]["hint"]
    text = invoke(desk, ["container", "check"])
    assert text.exit_code == 9 and "FAIL  storage" in text.stdout


def test_check_reports_a_missing_runtime_and_missing_aws_credentials(desk):
    (desk.bin / "podman").unlink()
    desk.obj["aws_session"] = FakeSession(method=None)
    result = invoke(desk, ["container", "check", "--json"])
    assert result.exit_code == 9
    checks = {c["id"]: c for c in envelope(result)["data"]["checks"]}
    assert checks["runtime"]["status"] == "fail" and "README.md" in checks["runtime"]["hint"]
    assert checks["aws"]["status"] == "warn" and "one-time setup" in checks["aws"]["hint"]


def test_check_flags_docker_without_cdi_and_rootful_docker(desk):
    (desk.bin / "podman").unlink()
    _exe(desk.bin / "docker")
    desk.obj["runner"] = FakeRuntime(kind="docker", info={"ServerVersion": "27.5.1", "CDISpecDirs": [],
                                                          "SecurityOptions": ["name=seccomp,profile=builtin"]})
    checks = {c["id"]: c["status"] for c in envelope(invoke(desk, ["container", "check", "--json"]))["data"]["checks"]}
    assert checks["runtime"] == "warn" and checks["docker-cdi"] == "fail"


def test_check_fails_for_storage_under_a_folder_that_others_can_change(desk):
    shared = desk.tmp / "scratch"
    storage = shared / "storage"
    storage.mkdir(parents=True)
    storage.chmod(0o700)
    shared.chmod(0o777)  # writable by everyone and without the sticky bit: another user could swap the storage
    desk.obj["runner"] = FakeRuntime(info={"host": {"security": {"rootless": True}},
                                           "store": {"graphRoot": str(storage), "graphDriverName": "overlay"}})
    try:
        result = invoke(desk, ["container", "check", "--json"])
    finally:
        shared.chmod(0o700)
    assert result.exit_code == 9
    storage_check = next(c for c in envelope(result)["data"]["checks"] if c["id"] == "storage")
    assert storage_check["status"] == "fail" and "another user can change" in storage_check["message"]


def test_storage_inside_a_folder_of_another_user_is_unsafe():
    me = 4242
    tree = {"/": (0, 0o40755), "/var": (0, 0o40755), "/var/tmp": (0, 0o41777),
            "/var/tmp/containers-jdoe": (me, 0o40700), "/var/tmp/containers-mallory": (5151, 0o40777),
            "/srv": (0, 0o40777), "/srv/mine": (me, 0o40700)}

    def lstat(path):
        if path not in tree:
            raise FileNotFoundError(path)
        uid, mode = tree[path]
        return SimpleNamespace(st_uid=uid, st_mode=mode)

    assert cc.unsafe_ancestor("/var/tmp/containers-jdoe/storage", me, lstat) is None
    assert cc.unsafe_ancestor("/var/tmp/containers-new/storage", me, lstat) is None, "not created yet is fine"
    assert cc.unsafe_ancestor("/var/tmp/containers-mallory/storage", me, lstat) == "/var/tmp/containers-mallory"
    assert cc.unsafe_ancestor("/srv/mine/storage", me, lstat) == "/srv", "world-writable without the sticky bit"


# ----------------------------------------------------------------------------------------------- policy

def test_the_shipped_policy_is_read_only_least_privilege():
    template = json.loads((CONTAINERS / "ecr-pull-policy.json").read_text(encoding="utf-8"))
    statements = {s["Sid"]: s for s in template["Statement"]}
    assert set(statements) == {"EcrAuthorizationToken", "PullPaiImages"}
    assert all(s["Effect"] == "Allow" and not s.get("Condition") for s in statements.values())
    assert statements["EcrAuthorizationToken"] == {"Sid": "EcrAuthorizationToken", "Effect": "Allow",
                                                   "Action": "ecr:GetAuthorizationToken", "Resource": "*"}
    assert sorted(statements["PullPaiImages"]["Action"]) == [
        "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    assert statements["PullPaiImages"]["Resource"] == \
        "arn:<partition>:ecr:<region>:<account-id>:repository/<repository-prefix>/*"
    for statement in statements.values():
        actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        assert all("*" not in a for a in actions)
        assert not any(a.startswith(("ecr:Put", "ecr:Delete", "ecr:Set", "ecr:Upload", "ecr:Initiate",
                                     "ecr:Complete", "ecr:Create", "ecr:Tag", "ecr:Describe", "ecr:List"))
                       for a in actions)


def test_the_shipped_policy_file_is_the_cli_template():
    assert json.loads((CONTAINERS / cc.POLICY_FILE).read_text(encoding="utf-8")) == cc.POLICY_TEMPLATE


def test_policy_renders_for_the_account_and_region(desk):
    result = invoke(desk, ["container", "policy", "--account-id", ACCOUNT, "--region", REGION])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["Statement"][1]["Resource"] == f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/physical-ai/*"
    assert "One-time setup" in result.stderr and "operator" not in result.output
    # The setup goes through PAI's Terraform and bundle step OP-I3 (detached in the teardown), not by hand.
    assert "enable_desktop_containers = true" in result.stderr and "OP-I3" in result.stderr
    assert "terraform -chdir=edh-on-aws/infra output desktop_ecr_policy" in result.stderr
    assert "create-policy" not in result.stderr and "/edh/<cluster_id>/configuration/VdiNodeIAMRole" in result.stderr
    desk.obj["settings"] = SimpleNamespace(cluster_id="edh-example", aws_profile=None)
    result = invoke(desk, ["container", "policy", "--region", "cn-north-1", "--json"])
    assert result.exit_code == 0, result.output
    data = envelope(result)["data"]
    assert data["policy"]["Statement"][1]["Resource"] == f"arn:aws-cn:ecr:cn-north-1:{ACCOUNT}:repository/physical-ai/*"
    assert data["terraform_output"] == "desktop_ecr_policy" and data["bundle_step"] == "OP-I3"
    assert data["attach_to_role_parameter"] == "/edh/edh-example/configuration/VdiNodeIAMRole"
    assert desk.session.sts.calls == 1, "the account comes from the caller identity when not given"
    gov = cc.render_policy(account=ACCOUNT, region="us-gov-west-1", prefix="team/pai")
    assert gov["Statement"][1]["Resource"] == f"arn:aws-us-gov:ecr:us-gov-west-1:{ACCOUNT}:repository/team/pai/*"


@pytest.mark.parametrize("args", [["--account-id", "12345"], ["--region", "west"],
                                  ["--repository-prefix", "Bad Prefix"]])
def test_policy_refuses_malformed_inputs(desk, args):
    result = invoke(desk, ["container", "policy", "--account-id", ACCOUNT, "--region", REGION, *args])
    assert result.exit_code == 2


# ----------------------------------------------------------------------------------------------- wiring

def test_the_container_group_and_its_commands():
    group = make_cli().commands["container"]
    assert set(group.commands) == {"login", "pull", "run", "list", "check", "policy"}
    for name, command in group.commands.items():
        assert command.help, name
    params = {p.name for p in group.commands["run"].params} | {p.name for p in group.commands["pull"].params}
    assert not params & {"shared", "method", "bind", "keep_env", "store"}, "no Apptainer options are left"
    assert callable(cc.imds_region), "pai edh env reads the instance's Region through this function"


def test_no_apptainer_workflow_or_application_support_is_left():
    import pai.edh as edh_package

    modules = {p.stem for p in Path(edh_package.__file__).parent.glob("cmd_*.py")}
    assert "cmd_apps" not in modules
    assert not (REPO / "edh-on-aws" / "applications").exists()
    assert sorted(p.name for p in CONTAINERS.iterdir() if not p.name.startswith(".")) == [
        "README.md", "ecr-pull-policy.json"], "the container folder ships the policy and its README only"
    source = Path(cc.__file__).read_text(encoding="utf-8") + (CONTAINERS / "README.md").read_text(encoding="utf-8")
    assert not re.search(r"(?i)apptainer|singularity|\.sif\b|--nv\b|EDH operator", source)
    for scope in ("user.json", "operator.json"):
        document = json.loads((REPO / "pai" / "edh" / "scopes" / scope).read_text(encoding="utf-8"))
        paths = list(document["allow"]) + list(document.get("deny") or {})
        assert not [p for p in paths if p.startswith(("/api/applications", "/api/scheduler"))], scope


def test_the_pai_cli_registers_the_container_commands_without_admin_apps():
    from pai.commands import edh as edh_command

    edh_command.register(click.Group("pai"))
    group = edh_command.edh_group
    assert {"login", "pull", "run", "list"} <= set(group.commands["container"].commands)
    admin = group.commands.get("admin")
    if admin is not None:
        assert "apps" not in admin.commands
