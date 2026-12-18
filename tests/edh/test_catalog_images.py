"""Tests for `pai edh admin catalog images`: the run-contract layer appended inside the registry, the podman and
docker fallback, and the image lock that edh-on-aws/infra reads.

Nothing here calls AWS or runs a container runtime. ``FakeEcr`` is an in-memory registry with the semantics the
command relies on: manifests and blobs are stored by their SHA-256 digest and checked on upload, a manifest may only
reference blobs that exist, tags of an immutable repository cannot be overwritten, manifest lists hold per-platform
manifests, and every call is recorded. A fake runner plays podman and docker. The tests check:

* Docker v2 and OCI manifests, and a manifest list from which linux/amd64 is chosen;
* the layer is deterministic (mtime 0, owner 0:0) and holds exactly the shim, pai_run.py and entrypoint.json;
* the new configuration: ENTRYPOINT the shim, CMD kept, the four labels, one more diff id and history entry;
* idempotency, and that a tag is never moved: an existing layered tag of another base image is refused;
* a re-pushed base tag gets a new layered tag, because the tag carries the base digest;
* the shim carries the base ENTRYPOINT, and the podman fallback's Containerfile declares the base CMD again;
* the image lock (pinned digests, contract and features from the labels), the digest changes, the lifecycle-rule
  and pattern warnings, dry runs that write nothing, and the exit codes of the failure paths.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import shutil
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from pai.edh import cmd_catalog_admin as cca

REPO = Path(__file__).resolve().parents[2]
JOB_LAYER = REPO / "edh-on-aws" / "catalog" / "job-layer"
ACCOUNT = "111122223333"
REGION = "eu-west-1"
HOST = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
NOW = "2026-12-18T09:00:00Z"
PASSWORD = "ecr-password-" + "p" * 40
PUSHED = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def cli_runner():
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def make_cli():
    @click.group()
    @click.pass_context
    def edh(ctx):
        ctx.ensure_object(dict)

    cca.register(edh)
    return edh


# ----------------------------------------------------------------------------------------------- the fake registry

class FakeClientError(Exception):
    """Shaped like botocore's ClientError (the code in response["Error"]["Code"])."""

    def __init__(self, code: str):
        super().__init__(f"An error occurred ({code})")
        self.response = {"Error": {"Code": code, "Message": "refused"}}


class FakeEcr:
    """One account's ECR registry in one Region, in memory."""

    def __init__(self, page_size: int = 2, part_size: int = 4096):
        self.repos: dict = {}
        self.calls: list = []
        self.uploads: dict = {}
        self.page_size, self.part_size = page_size, part_size
        self.denied: set = set()
        self.lifecycle: dict = {}
        self.tamper: set = set()

    # ------------------------------------------------------------------ setup helpers
    def create(self, name: str, immutable: bool = False) -> None:
        self.repos[name] = {"blobs": {}, "manifests": {}, "tags": {}, "pushed": {}, "immutable": immutable}

    def put_blob(self, repo: str, data: bytes) -> str:
        digest = sha(data)
        self.repos[repo]["blobs"][digest] = data
        return digest

    def store_manifest(self, repo: str, text: str, media: str, tag: str | None = None,
                       pushed: datetime | None = None) -> str:
        digest = sha(text.encode())
        r = self.repos[repo]
        r["manifests"][digest] = (media, text)
        r["pushed"][digest] = pushed or PUSHED
        if tag:
            r["tags"][tag] = digest
        return digest

    def fetch(self, url: str, limit: int) -> bytes:
        assert url.startswith("https://ecr-blobs.invalid/")
        repo, digest = url[len("https://ecr-blobs.invalid/"):].rsplit("/", 1)
        return self.repos[repo]["blobs"][digest][:limit + 1]

    def _check(self, op: str, **kwargs):
        self.calls.append((op, kwargs))
        if op in self.denied:
            raise FakeClientError("AccessDeniedException")
        repo = kwargs.get("repositoryName")
        if repo is not None and repo not in self.repos:
            raise FakeClientError("RepositoryNotFoundException")
        return self.repos.get(repo)

    def ops(self, name: str) -> list:
        return [kwargs for op, kwargs in self.calls if op == name]

    # ------------------------------------------------------------------ the ECR API
    def describe_repositories(self, repositoryNames):
        self.calls.append(("describe_repositories", {"repositoryNames": repositoryNames}))
        if "describe_repositories" in self.denied:
            raise FakeClientError("AccessDeniedException")
        found = []
        for name in repositoryNames:
            if name not in self.repos:
                raise FakeClientError("RepositoryNotFoundException")
            found.append({"repositoryName": name, "registryId": ACCOUNT, "repositoryUri": f"{HOST}/{name}",
                          "imageTagMutability": "IMMUTABLE" if self.repos[name]["immutable"] else "MUTABLE"})
        return {"repositories": found}

    def describe_images(self, repositoryName, filter=None, maxResults=None, nextToken=None):  # noqa: A002
        r = self._check("describe_images", repositoryName=repositoryName, nextToken=nextToken)
        by_digest: dict = {}
        for tag, digest in sorted(r["tags"].items()):
            by_digest.setdefault(digest, []).append(tag)
        details = [{"imageDigest": d, "imageTags": tags, "imagePushedAt": r["pushed"][d],
                    "imageManifestMediaType": r["manifests"][d][0]} for d, tags in sorted(by_digest.items())]
        start = int(nextToken or 0)
        page = details[start:start + self.page_size]
        answer = {"imageDetails": page}
        if start + self.page_size < len(details):
            answer["nextToken"] = str(start + self.page_size)
        return answer

    def batch_get_image(self, repositoryName, imageIds, acceptedMediaTypes=None):
        r = self._check("batch_get_image", repositoryName=repositoryName, imageIds=imageIds)
        images, failures = [], []
        for image_id in imageIds:
            digest = r["tags"].get(image_id["imageTag"]) if "imageTag" in image_id else image_id.get("imageDigest")
            if digest not in r["manifests"]:
                failures.append({"imageId": image_id, "failureCode": "ImageNotFound"})
                continue
            media, text = r["manifests"][digest]
            if digest in self.tamper:
                text = text.replace("}", " }", 1)
            images.append({"imageId": dict(image_id, imageDigest=digest), "imageManifest": text,
                           "imageManifestMediaType": media})
        return {"images": images, "failures": failures}

    def get_download_url_for_layer(self, repositoryName, layerDigest):
        r = self._check("get_download_url_for_layer", repositoryName=repositoryName, layerDigest=layerDigest)
        if layerDigest not in r["blobs"]:
            raise FakeClientError("LayersNotFoundException")
        return {"downloadUrl": f"https://ecr-blobs.invalid/{repositoryName}/{layerDigest}",
                "layerDigest": layerDigest}

    def batch_check_layer_availability(self, repositoryName, layerDigests):
        r = self._check("batch_check_layer_availability", repositoryName=repositoryName, layerDigests=layerDigests)
        layers = [{"layerDigest": d, "layerAvailability": "AVAILABLE"} for d in layerDigests if d in r["blobs"]]
        failures = [{"layerDigest": d, "failureCode": "MissingLayerDigest"} for d in layerDigests
                    if d not in r["blobs"]]
        return {"layers": layers, "failures": failures}

    def initiate_layer_upload(self, repositoryName):
        self._check("initiate_layer_upload", repositoryName=repositoryName)
        upload = f"upload-{len(self.uploads) + 1}"
        self.uploads[upload] = bytearray()
        return {"uploadId": upload, "partSize": self.part_size}

    def upload_layer_part(self, repositoryName, uploadId, partFirstByte, partLastByte, layerPartBlob):
        self._check("upload_layer_part", repositoryName=repositoryName, uploadId=uploadId,
                    partFirstByte=partFirstByte, partLastByte=partLastByte)
        buffer = self.uploads[uploadId]
        assert partFirstByte == len(buffer) and partLastByte == partFirstByte + len(layerPartBlob) - 1
        assert len(layerPartBlob) <= self.part_size
        buffer += layerPartBlob
        return {"lastByteReceived": partLastByte}

    def complete_layer_upload(self, repositoryName, uploadId, layerDigests):
        r = self._check("complete_layer_upload", repositoryName=repositoryName, uploadId=uploadId,
                        layerDigests=layerDigests)
        data = bytes(self.uploads.pop(uploadId))
        if sha(data) != layerDigests[0]:
            raise FakeClientError("InvalidLayerException")
        if layerDigests[0] in r["blobs"]:
            raise FakeClientError("LayerAlreadyExistsException")
        r["blobs"][layerDigests[0]] = data
        return {"layerDigest": layerDigests[0]}

    def put_image(self, repositoryName, imageManifest, imageManifestMediaType=None, imageTag=None, imageDigest=None):
        r = self._check("put_image", repositoryName=repositoryName, imageTag=imageTag)
        digest = sha(imageManifest.encode())
        if imageDigest is not None and imageDigest != digest:
            raise FakeClientError("InvalidParameterException")
        manifest = json.loads(imageManifest)
        for blob in [manifest["config"]] + manifest["layers"]:
            if blob["digest"] not in r["blobs"]:
                raise FakeClientError("LayersNotFoundException")
        current = r["tags"].get(imageTag)
        if current == digest:
            raise FakeClientError("ImageAlreadyExistsException")
        if current is not None and r["immutable"]:
            raise FakeClientError("ImageTagAlreadyExistsException")
        self.store_manifest(repositoryName, imageManifest, imageManifestMediaType, imageTag,
                            PUSHED + timedelta(days=30))
        return {"image": {"imageId": {"imageDigest": digest, "imageTag": imageTag}}}

    def get_lifecycle_policy(self, repositoryName):
        self._check("get_lifecycle_policy", repositoryName=repositoryName)
        if repositoryName not in self.lifecycle:
            raise FakeClientError("LifecyclePolicyNotFoundException")
        return {"lifecyclePolicyText": json.dumps(self.lifecycle[repositoryName])}

    def get_authorization_token(self):
        self.calls.append(("get_authorization_token", {}))
        token = base64.b64encode(f"AWS:{PASSWORD}".encode()).decode()
        return {"authorizationData": [{"authorizationToken": token, "proxyEndpoint": f"https://{HOST}",
                                       "expiresAt": datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc)}]}


class FakeSession:
    def __init__(self, ecr: FakeEcr, region: str | None = REGION):
        self.ecr, self.region_name = ecr, region

    def client(self, name, region_name=None):
        assert name == "ecr", name
        return self.ecr


def layer_blob(text: str) -> tuple:
    """A small gzipped tar layer and its diff id."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo(f"opt/{text}.txt")
        data = text.encode()
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    packed = gzip.compress(raw.getvalue(), mtime=0)
    return packed, sha(raw.getvalue())


def push_base(ecr: FakeEcr, repo: str, tag: str, *, entrypoint=None, cmd=("train",), media="docker",
              arch="amd64", labels=None, history=True, seed="base", pushed=None, workdir="/opt/ml/code",
              user="") -> str:
    """Pushes a two-layer base image and tags it; returns its manifest digest."""
    if repo not in ecr.repos:
        ecr.create(repo)
    layers = [layer_blob(f"{seed}-{i}") for i in range(2)]
    config = {"architecture": arch, "os": "linux", "created": "2026-11-30T10:00:00Z",
              "config": {"Env": ["PATH=/usr/local/bin:/usr/bin:/bin"], "Entrypoint": entrypoint,
                         "Cmd": list(cmd) if cmd is not None else None, "WorkingDir": workdir, "User": user,
                         "Labels": dict(labels or {"org.example.base": seed})},
              "rootfs": {"type": "layers", "diff_ids": [d for _, d in layers]}}
    if history:
        config["history"] = [{"created": "2026-11-30T10:00:00Z", "created_by": f"layer {i}"} for i in range(2)]
    config_bytes = json.dumps(config).encode()
    config_digest = ecr.put_blob(repo, config_bytes)
    for blob, _ in layers:
        ecr.put_blob(repo, blob)
    if media == "oci":
        manifest = {"schemaVersion": 2, "mediaType": cca.OCI_MANIFEST,
                    "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "size": len(config_bytes),
                               "digest": config_digest},
                    "layers": [{"mediaType": cca.OCI_LAYER, "size": len(b), "digest": sha(b)} for b, _ in layers],
                    "annotations": {"org.example": "kept"}}
        media_type = cca.OCI_MANIFEST
    else:
        manifest = {"schemaVersion": 2, "mediaType": cca.DOCKER_MANIFEST,
                    "config": {"mediaType": "application/vnd.docker.container.image.v1+json",
                               "size": len(config_bytes), "digest": config_digest},
                    "layers": [{"mediaType": cca.DOCKER_LAYER, "size": len(b), "digest": sha(b)} for b, _ in layers]}
        media_type = cca.DOCKER_MANIFEST
    return ecr.store_manifest(repo, json.dumps(manifest, indent=3), media_type, tag, pushed)


def push_index(ecr: FakeEcr, repo: str, tag: str, amd64: str, arm64: str) -> str:
    index = {"schemaVersion": 2, "mediaType": cca.OCI_INDEX, "manifests": [
        {"mediaType": cca.DOCKER_MANIFEST, "digest": arm64, "size": 1, "platform": {"os": "linux",
                                                                                    "architecture": "arm64"}},
        {"mediaType": cca.DOCKER_MANIFEST, "digest": amd64, "size": 1, "platform": {"os": "linux",
                                                                                    "architecture": "amd64"}}]}
    return ecr.store_manifest(repo, json.dumps(index), cca.OCI_INDEX, tag)


def image_of(ecr: FakeEcr, repo: str, tag: str) -> tuple:
    """(manifest, config) of a tag in the fake registry."""
    r = ecr.repos[repo]
    media, text = r["manifests"][r["tags"][tag]]
    manifest = json.loads(text)
    config = json.loads(r["blobs"][manifest["config"]["digest"]])
    return manifest, config


def layer_members(ecr: FakeEcr, repo: str, digest: str) -> dict:
    data = gzip.decompress(ecr.repos[repo]["blobs"][digest])
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: (m, tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()}


# ----------------------------------------------------------------------------------------------- the catalog lock

def entry(key, contract, enabled=True, requires_contract=False, entrypoint=None, features=(), cmd=("batch-train",)):
    compiled = {"id": "x", "enabled_by_default": enabled,
                "image": {"key": key, "contract": contract, "requires_features": list(features),
                          "requires_contract": requires_contract},
                "entrypoint": {"cmd": list(cmd), "entrypoint": entrypoint}}
    return {"version": 1, "digest": "sha256:" + "1" * 64, "origin": "builtin", "docs": {"title": "t"},
            "compiled": compiled}


def lock_document() -> dict:
    return {
        "schema": cca.LOCK_SCHEMA, "generated_by": "pai 0.2.0", "min_cli_version": "0.2.0",
        "catalog_digest": "sha256:" + "0" * 64, "sources": [], "base": None,
        "images": {
            "isaac-lab": {"repository": "{project}/isaac-lab", "tag": "3.0.0-beta2-g1", "tag_pattern": None,
                          "python": "/usr/local/bin/python3"},
            "gr00t-training-n17": {"repository": "{project}/gr00t-training", "tag": None,
                                   "tag_pattern": "^n17-[0-9]{8}$", "python": "/usr/bin/python3"},
            "arena-base": {"repository": "{project}/isaac-lab", "tag": "arena-base-0.2.1-torchfix",
                           "tag_pattern": None, "python": None},
            "arena-g1-velocity": {"repository": "{project}/isaac-lab", "tag": "arena-g1-velocity",
                                  "tag_pattern": None, "python": "/isaac-sim/kit/python/bin/python3"},
            "arena-g1-dex3": {"repository": "{project}/isaac-lab", "tag": "arena-g1-dex3", "tag_pattern": None,
                              "python": "/isaac-sim/kit/python/bin/python3"},
        },
        "entries": {
            "gpu-check": entry("isaac-lab", "v1"),
            "isaac-lab-ppo": entry("isaac-lab", "v1"),
            "gpu-check-gr00t": entry("gr00t-training-n17", "v1", requires_contract=True,
                                     entrypoint=["/bin/bash", "-c"]),
            "gr00t-n17-finetune": entry("gr00t-training-n17", "v1"),
            "arena-smoke": entry("arena-base", "none"),
            "arena-g1-velocity-eval": entry("arena-g1-velocity", "v1", requires_contract=True, cmd=()),
            "arena-g1-dex3-eval": entry("arena-g1-dex3", "v1", enabled=False, features=["arena-dex3-io=v2"],
                                        cmd=()),
        },
    }


@pytest.fixture
def lock_file(tmp_path) -> Path:
    path = tmp_path / "catalog.lock.json"
    path.write_text(json.dumps(lock_document()))
    return path


@pytest.fixture
def ecr() -> FakeEcr:
    registry = FakeEcr()
    push_base(registry, "physical-ai/isaac-lab", "3.0.0-beta2-g1", entrypoint=None, cmd=("train",))
    return registry


def run(ecr: FakeEcr, lock_file: Path, *args, session=None, runner=None, git=None, environ=None):
    obj = {"aws_session": session or FakeSession(ecr), "fetch": ecr.fetch, "repo_root": str(REPO), "now": NOW,
           "git_runner": git or (lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))}
    if runner is not None:
        obj["runner"] = runner
    if environ is not None:
        obj["environ"] = environ
    return cli_runner().invoke(make_cli(), ["admin", "catalog", "images", "--lock", str(lock_file), *args], obj=obj)


def read_lock(path: Path) -> dict:
    return json.loads(path.read_text())["catalog_images"]


def build_id(python: str) -> str:
    return cca.read_layer_files(JOB_LAYER).build_id(python)


# ----------------------------------------------------------------------------------------------- the registry builder

def test_the_registry_builder_appends_one_layer_and_writes_the_image_lock(ecr, lock_file, tmp_path):
    out = tmp_path / "catalog-images.auto.tfvars.json"
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out))
    assert result.exit_code == 0, result.output + result.stderr
    base_digest = ecr.repos["physical-ai/isaac-lab"]["tags"]["3.0.0-beta2-g1"]
    target = f"3.0.0-beta2-g1-pairun1-{build_id('/usr/local/bin/python3')}-{base_digest[7:15]}"
    assert [p["imageTag"] for p in ecr.ops("put_image")] == [target]
    manifest, config = image_of(ecr, "physical-ai/isaac-lab", target)
    base_manifest, base_config = image_of(ecr, "physical-ai/isaac-lab", "3.0.0-beta2-g1")
    assert manifest["mediaType"] == cca.DOCKER_MANIFEST
    assert manifest["layers"][:2] == base_manifest["layers"] and len(manifest["layers"]) == 3
    assert manifest["layers"][2]["mediaType"] == cca.DOCKER_LAYER
    inner = config["config"]
    assert inner["Entrypoint"] == ["/usr/local/lib/pai/pai-run"] and inner["Cmd"] == ["train"]
    assert inner["WorkingDir"] == "/opt/ml/code" and inner["Env"] == base_config["config"]["Env"]
    assert inner["Labels"] == {"org.example.base": "base", "ai.pai.run-contract": "v1",
                               "ai.pai.run-contract.build": build_id("/usr/local/bin/python3"),
                               "ai.pai.base-digest": base_digest, "ai.pai.base-tag": "3.0.0-beta2-g1"}
    assert config["rootfs"]["diff_ids"][:2] == base_config["rootfs"]["diff_ids"]
    assert len(config["rootfs"]["diff_ids"]) == 3 and len(config["history"]) == 3
    assert config["history"][-1]["created"] == "1970-01-01T00:00:00Z"
    diff = hashlib.sha256(gzip.decompress(ecr.repos["physical-ai/isaac-lab"]["blobs"][manifest["layers"][2]
                                                                                    ["digest"]])).hexdigest()
    assert config["rootfs"]["diff_ids"][2] == "sha256:" + diff
    lock = read_lock(out)
    assert set(lock) == {"isaac-lab"}
    pushed = ecr.repos["physical-ai/isaac-lab"]["tags"][target]
    assert lock["isaac-lab"] == {"uri": f"{HOST}/physical-ai/isaac-lab@{pushed}", "tag": target,
                                 "base_uri": f"{HOST}/physical-ai/isaac-lab@{base_digest}",
                                 "base_tag": "3.0.0-beta2-g1", "contract": "v1", "features": [],
                                 "platform": "linux/amd64", "resolved_at": NOW}
    assert "built" in result.output and "terraform -chdir=edh-on-aws/infra apply" in result.output
    assert ACCOUNT not in result.output, "the table names images without the registry host"


def test_the_layer_holds_exactly_the_shim_the_wrapper_and_the_entrypoint_record(ecr, lock_file, tmp_path):
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build")
    assert result.exit_code == 0, result.stderr
    target = ecr.ops("put_image")[0]["imageTag"]
    manifest, _ = image_of(ecr, "physical-ai/isaac-lab", target)
    members = layer_members(ecr, "physical-ai/isaac-lab", manifest["layers"][2]["digest"])
    assert sorted(members) == ["etc/pai", "etc/pai/entrypoint.json", "usr/local/lib/pai",
                               "usr/local/lib/pai/pai-run", "usr/local/lib/pai/pai_run.py"]
    for name, (info, _data) in members.items():
        assert (info.mtime, info.uid, info.gid, info.uname, info.gname) == (0, 0, 0, "", ""), name
    assert members["etc/pai"][0].isdir() and members["etc/pai"][0].mode == 0o755
    assert members["usr/local/lib/pai/pai-run"][0].mode == 0o755
    assert members["usr/local/lib/pai/pai_run.py"][0].mode == 0o644
    assert members["etc/pai/entrypoint.json"][0].mode == 0o644
    assert members["usr/local/lib/pai/pai_run.py"][1] == (JOB_LAYER / "pai_run.py").read_bytes()
    record = json.loads(members["etc/pai/entrypoint.json"][1])
    assert record == {"Entrypoint": None, "Cmd": ["train"], "WorkingDir": "/opt/ml/code", "User": ""}
    shim = members["usr/local/lib/pai/pai-run"][1].decode()
    assert "PAI_RUN_KEY_PYTHON='/usr/local/bin/python3'" in shim and "@@" not in shim
    assert 'exec "$@"' in shim, "an image without ENTRYPOINT runs its command directly"
    blob = ecr.repos["physical-ai/isaac-lab"]["blobs"][manifest["layers"][2]["digest"]]
    assert blob[:2] == b"\x1f\x8b" and blob[4:8] == b"\0\0\0\0", "gzip header with mtime 0"
    assert blob[3] & 0x08 == 0, "no file name in the gzip header"


def test_the_layer_is_deterministic():
    files = cca.read_layer_files(JOB_LAYER)
    config = {"config": {"Entrypoint": ["/opt/ml/code/entrypoint.sh"], "Cmd": None}}
    first = cca.build_layer(cca.layer_files(files, "/usr/bin/python3", config))
    second = cca.build_layer(cca.layer_files(files, "/usr/bin/python3", json.loads(json.dumps(config))))
    assert first == second
    other = cca.build_layer(cca.layer_files(files, "/usr/local/bin/python3", config))
    assert other[1] != first[1]


def test_an_oci_image_keeps_the_oci_media_types(lock_file):
    registry = FakeEcr()
    push_base(registry, "physical-ai/isaac-lab", "3.0.0-beta2-g1", media="oci")
    result = run(registry, lock_file, "gpu-check", "--build")
    assert result.exit_code == 0, result.stderr
    manifest, _ = image_of(registry, "physical-ai/isaac-lab", registry.ops("put_image")[0]["imageTag"])
    assert manifest["mediaType"] == cca.OCI_MANIFEST and manifest["layers"][2]["mediaType"] == cca.OCI_LAYER
    assert manifest["config"]["mediaType"] == "application/vnd.oci.image.config.v1+json"
    assert manifest["annotations"] == {"org.example": "kept"}


def test_a_manifest_list_selects_the_linux_amd64_image(lock_file, tmp_path):
    registry = FakeEcr()
    amd = push_base(registry, "physical-ai/isaac-lab", None, seed="amd")
    arm = push_base(registry, "physical-ai/isaac-lab", None, seed="arm", arch="arm64")
    push_index(registry, "physical-ai/isaac-lab", "3.0.0-beta2-g1", amd, arm)
    out = tmp_path / "lock.json"
    result = run(registry, lock_file, "gpu-check", "--build", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    lock = read_lock(out)["isaac-lab"]
    assert lock["base_uri"].endswith("@" + amd) and lock["tag"].endswith("-" + amd[7:15])
    _, config = image_of(registry, "physical-ai/isaac-lab", lock["tag"])
    assert config["config"]["Labels"]["ai.pai.base-digest"] == amd and config["architecture"] == "amd64"


def test_blobs_are_uploaded_in_parts_and_only_when_missing(ecr, lock_file):
    ecr.part_size = 1000
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build")
    assert result.exit_code == 0, result.stderr
    assert len(ecr.ops("initiate_layer_upload")) == 2, "the layer and the new configuration"
    assert len(ecr.ops("upload_layer_part")) > 2, "the layer is larger than one part"
    target = ecr.ops("put_image")[0]["imageTag"]
    del ecr.repos["physical-ai/isaac-lab"]["tags"][target]          # pretend the tag was never pushed
    ecr.calls.clear()
    assert run(ecr, lock_file, "isaac-lab-ppo", "--build").exit_code == 0
    assert ecr.ops("initiate_layer_upload") == [], "both blobs exist already"
    assert [p["imageTag"] for p in ecr.ops("put_image")] == [target]


# ----------------------------------------------------------------------------------------------- tags and idempotency

def test_a_second_run_reuses_the_layered_tag_and_pushes_nothing(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    assert run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out)).exit_code == 0
    first = read_lock(out)
    ecr.calls.clear()
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    assert ecr.ops("put_image") == [] and ecr.ops("initiate_layer_upload") == []
    assert "reused" in result.output and read_lock(out) == first
    assert "Changes against the previous image lock" not in result.output


def test_an_existing_layered_tag_of_another_base_image_is_refused_and_never_moved(ecr, lock_file):
    base_digest = ecr.repos["physical-ai/isaac-lab"]["tags"]["3.0.0-beta2-g1"]
    target = f"3.0.0-beta2-g1-pairun1-{build_id('/usr/local/bin/python3')}-{base_digest[7:15]}"
    squatter = push_base(ecr, "physical-ai/isaac-lab", target, seed="squatter",
                         labels={"ai.pai.run-contract": "v1", "ai.pai.base-digest": "sha256:" + "9" * 64})
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build")
    assert result.exit_code == 8, result.output + result.stderr
    assert "never moves a tag" in result.stderr
    assert ecr.ops("put_image") == []
    assert ecr.repos["physical-ai/isaac-lab"]["tags"][target] == squatter


def test_a_tag_that_appears_during_the_build_is_not_overwritten(ecr, lock_file):
    original = ecr.complete_layer_upload
    base_digest = ecr.repos["physical-ai/isaac-lab"]["tags"]["3.0.0-beta2-g1"]
    target = f"3.0.0-beta2-g1-pairun1-{build_id('/usr/local/bin/python3')}-{base_digest[7:15]}"

    def racing(**kwargs):
        answer = original(**kwargs)
        if "physical-ai/isaac-lab" in ecr.repos and target not in ecr.repos["physical-ai/isaac-lab"]["tags"]:
            push_base(ecr, "physical-ai/isaac-lab", target, seed="racer")
        return answer

    ecr.complete_layer_upload = racing
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build")
    assert result.exit_code == 8 and ecr.ops("put_image") == []


def test_an_immutable_repository_refusing_the_tag_is_a_conflict(ecr, lock_file, monkeypatch):
    ecr.repos["physical-ai/isaac-lab"]["immutable"] = True
    monkeypatch.setattr(cca.Registry, "tag_digest", lambda self, repo, tag: None)
    real_put = ecr.put_image

    def refuse(**kwargs):
        ecr.calls.append(("put_image", kwargs))
        raise FakeClientError("ImageTagAlreadyExistsException")

    ecr.put_image = refuse
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build")
    assert result.exit_code == 8 and "immutable" in result.stderr
    ecr.put_image = real_put


def test_a_repushed_base_tag_gets_a_new_layered_tag(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    assert run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out)).exit_code == 0
    first = read_lock(out)["isaac-lab"]
    push_base(ecr, "physical-ai/isaac-lab", "3.0.0-beta2-g1", seed="rebuilt",
              pushed=PUSHED + timedelta(days=3))                       # PAI's build re-pushes the same tag
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    second = read_lock(out)["isaac-lab"]
    assert second["tag"] != first["tag"] and second["base_uri"] != first["base_uri"]
    tags = ecr.repos["physical-ai/isaac-lab"]["tags"]
    assert tags[first["tag"]] == first["uri"].rsplit("@", 1)[1], "the old layered tag still names its image"
    assert "Changes against the previous image lock" in result.output


def test_the_layered_tag_fits_into_128_characters():
    base_digest = "sha256:" + "ab" * 32
    assert len(cca.target_tag("t" * 97, "0123abcd", base_digest)) == 123
    with pytest.raises(cca.CatalogImageError):
        cca.check_base_tag("t" * 98)
    with pytest.raises(cca.CatalogImageError):
        cca.check_base_tag("latest")
    with pytest.raises(cca.CatalogImageError):
        cca.check_base_tag("3.0.0-pairun1-0123abcd-abababab")


def test_the_build_id_covers_the_wrapper_the_shim_template_and_the_python():
    files = cca.read_layer_files(JOB_LAYER)
    one = files.build_id("/usr/bin/python3")
    assert len(one) == 8 and int(one, 16) >= 0
    assert files.build_id("/usr/local/bin/python3") != one
    changed = cca.LayerFiles(files.wrapper + b"\n", files.shim_template, files.containerfile)
    assert changed.build_id("/usr/bin/python3") != one
    changed = cca.LayerFiles(files.wrapper, files.shim_template + b"\n", files.containerfile)
    assert changed.build_id("/usr/bin/python3") != one
    changed = cca.LayerFiles(files.wrapper, files.shim_template, files.containerfile + b"\n")
    assert changed.build_id("/usr/bin/python3") == one, "the fallback's Containerfile does not change the layer"


# ----------------------------------------------------------------------------------------------- the shim

def test_the_shim_carries_the_base_entrypoint_shell_quoted(tmp_path):
    template = (JOB_LAYER / "pai-run.sh").read_bytes()
    entrypoint = tmp_path / "entry point.sh"
    entrypoint.write_text('#!/bin/sh\nprintf "%s|" "$@"\n')
    entrypoint.chmod(0o755)
    shim = cca.render_shim(template, "/usr/bin/python3", [str(entrypoint), "it's quoted"]).decode()
    assert f"exec '{entrypoint}' 'it'\"'\"'s quoted' \"$@\"" in shim
    path = tmp_path / "pai-run"
    path.write_text(shim)
    env = {"PATH": "/usr/bin:/bin"}
    out = subprocess.run(["/bin/sh", str(path), "batch-train", "a b"], capture_output=True, text=True, env=env,
                         timeout=30)
    assert out.returncode == 0 and out.stdout == "it's quoted|batch-train|a b|"
    empty = cca.render_shim(template, "", None).decode()
    path.write_text(empty)
    out = subprocess.run(["/bin/sh", str(path)], capture_output=True, text=True, env=env, timeout=30)
    assert out.returncode == 127 and "no ENTRYPOINT and no command" in out.stderr
    with pytest.raises(cca.CatalogImageError):
        cca.render_shim(template, "/usr/bin/python3; rm -rf /", None)


# ----------------------------------------------------------------------------------------------- what gets locked

def test_entries_without_the_contract_lock_the_base_image_as_it_is(ecr, lock_file, tmp_path):
    push_base(ecr, "physical-ai/isaac-lab", "arena-base-0.2.1-torchfix", seed="arena")
    out = tmp_path / "lock.json"
    result = run(ecr, lock_file, "arena-smoke", "--build", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    assert ecr.ops("put_image") == []
    lock = read_lock(out)["arena-base"]
    digest = ecr.repos["physical-ai/isaac-lab"]["tags"]["arena-base-0.2.1-torchfix"]
    assert lock["contract"] == "none" and lock["tag"] == "arena-base-0.2.1-torchfix"
    assert lock["uri"] == lock["base_uri"] == f"{HOST}/physical-ai/isaac-lab@{digest}"


def test_a_base_image_that_carries_the_contract_and_its_features_is_locked_as_it_is(ecr, lock_file, tmp_path):
    push_base(ecr, "physical-ai/isaac-lab", "arena-g1-dex3", seed="dex3",
              labels={"ai.pai.run-contract": "v1", "ai.pai.feature.arena-dex3-io": "v2"})
    out = tmp_path / "lock.json"
    result = run(ecr, lock_file, "arena-g1-dex3-eval", "--build", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    assert ecr.ops("put_image") == []
    lock = read_lock(out)["arena-g1-dex3"]
    assert lock["contract"] == "v1" and lock["features"] == ["arena-dex3-io=v2"]
    assert "needs the image feature" not in result.stderr


def test_a_missing_feature_is_reported(ecr, lock_file):
    push_base(ecr, "physical-ai/isaac-lab", "arena-g1-dex3", seed="dex3")
    result = run(ecr, lock_file, "arena-g1-dex3-eval", "--build")
    assert result.exit_code == 0, result.stderr
    assert "arena-g1-dex3-eval needs the image feature arena-dex3-io=v2" in result.stderr


def test_the_tag_pattern_picks_the_newest_pushed_tag_and_warns_when_it_changed(lock_file, tmp_path):
    registry = FakeEcr()
    repo = "physical-ai/gr00t-training"
    push_base(registry, repo, "n17-20261201", entrypoint=["/opt/ml/code/entrypoint.sh"], cmd=None, seed="old",
              pushed=PUSHED)
    newest = push_base(registry, repo, "n17-20261215", entrypoint=["/opt/ml/code/entrypoint.sh"], cmd=None,
                       seed="new", pushed=PUSHED + timedelta(days=14))
    push_base(registry, repo, "n17", entrypoint=["/opt/ml/code/entrypoint.sh"], cmd=None, seed="moving",
              pushed=PUSHED + timedelta(days=20))
    out = tmp_path / "lock.json"
    out.write_text(json.dumps({"catalog_images": {"gr00t-training-n17": {
        "uri": f"{HOST}/{repo}@sha256:" + "5" * 64, "tag": "old", "base_uri": f"{HOST}/{repo}@sha256:" + "5" * 64,
        "base_tag": "n17-20261201", "contract": "v1", "features": [], "platform": "linux/amd64",
        "resolved_at": NOW}}}))
    result = run(registry, lock_file, "gr00t-n17-finetune", "--build", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    lock = read_lock(out)["gr00t-training-n17"]
    assert lock["base_tag"] == "n17-20261215" and lock["base_uri"].endswith("@" + newest)
    assert "the newest tag that matches ^n17-[0-9]{8}$ is now n17-20261215" in result.stderr
    assert "Changes against the previous image lock" in result.output
    shim = layer_members(registry, repo, image_of(registry, repo, lock["tag"])[0]["layers"][2]["digest"])
    assert "exec /opt/ml/code/entrypoint.sh \"$@\"" in shim["usr/local/lib/pai/pai-run"][1].decode()


def test_without_build_the_base_image_is_locked_with_a_warning(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    result = run(ecr, lock_file, "isaac-lab-ppo", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    assert ecr.ops("put_image") == []
    lock = read_lock(out)["isaac-lab"]
    assert lock["contract"] == "none" and lock["tag"] == "3.0.0-beta2-g1"
    assert "has no run-contract layer yet" in result.stderr and "--build" in result.stderr


def test_without_build_an_older_layer_of_the_same_base_image_is_used(ecr, lock_file, tmp_path):
    base_digest = ecr.repos["physical-ai/isaac-lab"]["tags"]["3.0.0-beta2-g1"]
    older = f"3.0.0-beta2-g1-pairun1-00000000-{base_digest[7:15]}"
    layered = push_base(ecr, "physical-ai/isaac-lab", older, seed="older",
                        labels={"ai.pai.run-contract": "v1", "ai.pai.base-digest": base_digest})
    out = tmp_path / "lock.json"
    result = run(ecr, lock_file, "isaac-lab-ppo", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    lock = read_lock(out)["isaac-lab"]
    assert lock["tag"] == older and lock["uri"].endswith("@" + layered) and lock["contract"] == "v1"
    assert "older run-contract build" in result.stderr


def test_without_build_the_previous_layered_image_is_kept_when_the_base_moved(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    assert run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out)).exit_code == 0
    first = read_lock(out)["isaac-lab"]
    push_base(ecr, "physical-ai/isaac-lab", "3.0.0-beta2-g1", seed="moved", pushed=PUSHED + timedelta(days=2))
    result = run(ecr, lock_file, "isaac-lab-ppo", "--write-lock", str(out))
    assert result.exit_code == 0, result.stderr
    assert read_lock(out)["isaac-lab"] == first
    assert "keeps the previously layered image" in result.stderr


def test_keys_that_were_not_processed_keep_their_previous_values(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    other = {"uri": f"{HOST}/physical-ai/gr00t-training@sha256:" + "4" * 64, "tag": "n17-x", "contract": "v1",
             "base_uri": f"{HOST}/physical-ai/gr00t-training@sha256:" + "3" * 64, "base_tag": "n17-20261201",
             "features": [], "platform": "linux/amd64", "resolved_at": "2026-12-01T00:00:00Z"}
    out.write_text(json.dumps({"catalog_images": {"gr00t-training-n17": other}}))
    assert run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out)).exit_code == 0
    lock = read_lock(out)
    assert lock["gr00t-training-n17"] == other and lock["isaac-lab"]["contract"] == "v1"


def test_a_failed_key_keeps_its_previous_value_and_the_others_are_locked(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    previous = {"uri": f"{HOST}/physical-ai/gr00t-training@sha256:" + "4" * 64, "tag": "n17-x", "contract": "v1",
                "base_uri": f"{HOST}/physical-ai/gr00t-training@sha256:" + "3" * 64, "base_tag": "n17-20261201",
                "features": [], "platform": "linux/amd64", "resolved_at": "2026-12-01T00:00:00Z"}
    out.write_text(json.dumps({"catalog_images": {"gr00t-training-n17": previous}}))
    result = run(ecr, lock_file, "isaac-lab-ppo", "gr00t-n17-finetune", "--build", "--write-lock", str(out))
    assert result.exit_code == 4, result.output + result.stderr
    assert "gr00t-training-n17" in result.stderr and "does not exist" in result.stderr
    lock = read_lock(out)
    assert lock["gr00t-training-n17"] == previous and lock["isaac-lab"]["contract"] == "v1"


# ----------------------------------------------------------------------------------------------- warnings and dry runs

def test_a_count_based_lifecycle_rule_is_flagged(ecr, lock_file):
    ecr.lifecycle["physical-ai/isaac-lab"] = {"rules": [{"rulePriority": 1, "selection": {
        "tagStatus": "any", "countType": "imageCountMoreThan", "countNumber": 5}, "action": {"type": "expire"}}]}
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build")
    assert result.exit_code == 0
    assert "count-based lifecycle rule (rule 1: keep 5 any images)" in result.stderr


def test_an_image_lock_that_is_not_git_ignored_is_flagged(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    seen = []

    def git(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "")

    result = run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out), git=git)
    assert result.exit_code == 0 and "is not git-ignored" in result.stderr
    assert seen and seen[0][:2] == ["git", "-C"] and "check-ignore" in seen[0]


def test_the_default_image_lock_path_is_git_ignored_in_this_checkout():
    path = REPO / cca.DEFAULT_IMAGE_LOCK
    if shutil.which("git") is None or cca.git_ignored(path) is None:
        pytest.skip("not a git checkout")
    assert cca.git_ignored(path), f"{cca.DEFAULT_IMAGE_LOCK} names the adopter's registry and must stay git-ignored"


def test_a_dry_run_reads_only_and_writes_nothing(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out), "--dry-run")
    assert result.exit_code == 0, result.stderr
    writes = {"put_image", "initiate_layer_upload", "upload_layer_part", "complete_layer_upload"}
    assert not [op for op, _ in ecr.calls if op in writes]
    assert not out.exists() and "would-build" in result.output and "not written" in result.output


def test_json_output_is_one_envelope(ecr, lock_file, tmp_path):
    out = tmp_path / "lock.json"
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build", "--write-lock", str(out), "--json")
    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["schema"] == "pai.edh/v1" and doc["command"] == "admin.catalog.images" and doc["ok"] is True
    image = doc["data"]["images"][0]
    assert image["key"] == "isaac-lab" and image["action"] == "built" and image["contract"] == "v1"
    assert doc["data"]["written"] is True and doc["data"]["region"] == REGION
    assert doc["data"]["changes"][0]["to"] == read_lock(out)["isaac-lab"]["uri"]


# ----------------------------------------------------------------------------------------------- refusals

def test_an_arm64_base_image_is_refused(lock_file):
    registry = FakeEcr()
    push_base(registry, "physical-ai/isaac-lab", "3.0.0-beta2-g1", arch="arm64")
    result = run(registry, lock_file, "gpu-check", "--build")
    assert result.exit_code == 2 and "linux/arm64, not linux/amd64" in result.stderr
    assert registry.ops("put_image") == []


def test_a_manifest_that_does_not_match_its_digest_is_refused(ecr, lock_file):
    ecr.tamper.add(ecr.repos["physical-ai/isaac-lab"]["tags"]["3.0.0-beta2-g1"])
    result = run(ecr, lock_file, "gpu-check", "--build")
    assert result.exit_code == 5 and "does not match its digest" in result.stderr
    assert "--builder podman" in result.stderr


def test_a_missing_tag_and_a_tag_pattern_without_a_match_are_not_found(lock_file):
    registry = FakeEcr()
    registry.create("physical-ai/isaac-lab")
    registry.create("physical-ai/gr00t-training")
    push_base(registry, "physical-ai/gr00t-training", "n17", seed="moving")
    result = run(registry, lock_file, "gpu-check", "gr00t-n17-finetune", "--build")
    assert result.exit_code == 4
    assert "physical-ai/isaac-lab:3.0.0-beta2-g1 is not in ECR" in result.stderr
    assert "no tag of physical-ai/gr00t-training matches ^n17-[0-9]{8}$" in result.stderr


def test_access_denied_is_an_auth_failure_with_the_permissions_to_grant(ecr, lock_file):
    ecr.denied.add("describe_repositories")
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build")
    assert result.exit_code == 3 and "ecr:BatchGetImage" in result.stderr and "ecr:PutImage" in result.stderr


def test_unknown_ids_and_bad_options_are_usage_errors(ecr, lock_file, tmp_path):
    result = run(ecr, lock_file, "isaac-lab-pp")
    assert result.exit_code == 2 and "Did you mean isaac-lab-ppo" in result.stderr
    result = run(ecr, lock_file, "--write-lock", "gpu-check")
    assert result.exit_code == 2 and "must end in .json" in result.stderr
    result = run(ecr, lock_file, "--tag", "isaac-lab=latest")
    assert result.exit_code == 2 and "latest" in result.stderr
    result = run(ecr, lock_file, "--repository", "nope=physical-ai/x")
    assert result.exit_code == 2 and "not in the catalog lock" in result.stderr
    assert ecr.calls == [], "usage errors never reach AWS"


def test_without_a_region_the_command_stops_before_any_call(ecr, lock_file):
    result = run(ecr, lock_file, "isaac-lab-ppo", session=FakeSession(ecr, region=None))
    assert result.exit_code == 2 and "--region" in result.stderr and ecr.calls == []


def test_a_lock_of_another_schema_is_refused(ecr, tmp_path):
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"schema": "pai.edh.image-catalog/v1"}))
    result = run(ecr, other)
    assert result.exit_code == 2 and cca.LOCK_SCHEMA in result.stderr


def test_repository_and_tag_overrides(lock_file, tmp_path):
    registry = FakeEcr()
    push_base(registry, "physical-ai/groot-training", "n17-20261231", entrypoint=["/opt/ml/code/entrypoint.sh"],
              cmd=None)
    out = tmp_path / "lock.json"
    result = run(registry, lock_file, "gr00t-n17-finetune", "--build", "--write-lock", str(out),
                 "--repository", "gr00t-training-n17=physical-ai/groot-training",
                 "--tag", "gr00t-training-n17=n17-20261231")
    assert result.exit_code == 0, result.stderr
    lock = read_lock(out)["gr00t-training-n17"]
    assert lock["base_tag"] == "n17-20261231" and "/physical-ai/groot-training@" in lock["uri"]


def test_the_project_name_fills_the_repository_placeholder(lock_file, tmp_path):
    registry = FakeEcr()
    push_base(registry, "team-x/isaac-lab", "3.0.0-beta2-g1")
    result = run(registry, lock_file, "gpu-check", "--build", "--project-name", "team-x")
    assert result.exit_code == 0, result.stderr
    assert registry.ops("put_image")[0]["repositoryName"] == "team-x/isaac-lab"


# ----------------------------------------------------------------------------------------------- podman and docker

class FakeRuntime:
    """Plays podman or docker: records argv, environment and the build folder, and on push puts the image into the
    fake registry the way the real builder would (FROM the base, three files, the labels, the CMD)."""

    def __init__(self, ecr: FakeEcr):
        self.ecr, self.calls, self.folder = ecr, [], None
        self.containerfile = None
        self.files = {}

    def __call__(self, argv, env=None, **kwargs):
        self.calls.append((list(argv), dict(env or {})))
        if "build" in argv:
            folder = Path(argv[-1])
            self.containerfile = (folder / "Containerfile").read_text()
            self.files = {p.name: (p.stat().st_mode & 0o777, p.read_bytes()) for p in folder.iterdir()}
            assert "--authfile" in argv or "--config" in argv
        if "push" in argv:
            reference = argv[-1]
            repo, tag = reference.split("/", 1)[1].rsplit(":", 1)
            labels = {}
            for name, value in __import__("re").findall(r'(ai\.pai\.[a-z.-]+)="([^"]*)"', self.containerfile):
                labels[name] = value
            push_base(self.ecr, repo, tag, seed="runtime-" + tag, labels=labels)
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def fake_bin(tmp_path) -> Path:
    folder = tmp_path / "bin"
    folder.mkdir()
    for name in ("podman", "docker"):
        tool = folder / name
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
    return folder


def test_the_podman_fallback_declares_the_base_cmd_again(lock_file, tmp_path, fake_bin):
    registry = FakeEcr()
    velocity_cmd = ["/bin/bash", "-c", "ldconfig && exec /isaac-sim/python.sh /workspace/g1-velocity/eval.py"]
    base = push_base(registry, "physical-ai/isaac-lab", "arena-g1-velocity", entrypoint=None, cmd=velocity_cmd)
    runtime = FakeRuntime(registry)
    out = tmp_path / "lock.json"
    result = run(registry, lock_file, "arena-g1-velocity-eval", "--build", "--builder", "podman", "--write-lock",
                 str(out), runner=runtime, environ={"PATH": str(fake_bin), "HOME": str(tmp_path)})
    assert result.exit_code == 0, result.output + result.stderr
    text = runtime.containerfile
    assert f"FROM {HOST}/physical-ai/isaac-lab@{base}" in text
    assert 'ENTRYPOINT ["/usr/local/lib/pai/pai-run"]' in text
    assert "CMD " + json.dumps(velocity_cmd) in text
    assert text.index("ENTRYPOINT") < text.index("CMD [")
    assert f'ai.pai.base-digest="{base}"' in text and 'ai.pai.run-contract="v1"' in text
    assert runtime.files["pai-run"][0] == 0o755 and runtime.files["pai_run.py"][0] == 0o644
    assert runtime.files["pai_run.py"][1] == (JOB_LAYER / "pai_run.py").read_bytes()
    assert json.loads(runtime.files["entrypoint.json"][1])["Cmd"] == velocity_cmd
    build_argv, build_env = runtime.calls[0]
    assert build_argv[1:3] == ["build", "--authfile"] and "--platform" in build_argv and "linux/amd64" in build_argv
    assert "--format" in build_argv and runtime.calls[1][0][1] == "push"
    for argv, env in runtime.calls:
        assert PASSWORD not in " ".join(argv) and PASSWORD not in json.dumps(env)
    assert not Path(build_argv[3]).exists(), "the temporary auth file is removed"
    lock = read_lock(out)["arena-g1-velocity"]
    assert lock["contract"] == "v1" and lock["tag"].startswith("arena-g1-velocity-pairun1-")
    assert PASSWORD not in result.output + result.stderr


def test_the_docker_fallback_uses_a_temporary_config_folder(ecr, lock_file, tmp_path, fake_bin):
    runtime = FakeRuntime(ecr)
    result = run(ecr, lock_file, "isaac-lab-ppo", "--build", "--builder", "docker", runner=runtime,
                 environ={"PATH": str(fake_bin), "HOME": str(tmp_path)})
    assert result.exit_code == 0, result.output + result.stderr
    build_argv, _ = runtime.calls[0]
    assert build_argv[1] == "--config" and build_argv[3] == "build"
    assert runtime.calls[1][0][1] == "--config" and runtime.calls[1][0][3] == "push"
    assert "CMD [\"train\"]" in runtime.containerfile


def test_a_failing_runtime_build_is_reported(ecr, lock_file, tmp_path, fake_bin):
    def failing(argv, env=None, **kwargs):
        return subprocess.CompletedProcess(argv, 125, "", "Error: something broke\n")

    result = run(ecr, lock_file, "isaac-lab-ppo", "--build", "--builder", "podman", runner=failing,
                 environ={"PATH": str(fake_bin), "HOME": str(tmp_path)})
    assert result.exit_code == 5 and "podman build failed with exit code 125" in result.stderr


def test_the_containerfile_template_and_its_rendering():
    template = (JOB_LAYER / "Containerfile").read_bytes()
    rendered = cca.render_containerfile(template, "host/repo@sha256:" + "a" * 64,
                                        {"ai.pai.run-contract": "v1"}, None).decode()
    assert "@@" not in rendered and "# The base image has no CMD." in rendered
    assert rendered.count("COPY ") == 3 and 'LABEL ai.pai.run-contract="v1"' in rendered


# ----------------------------------------------------------------------------------------------- registration and files

def test_registration_shares_the_admin_and_catalog_groups():
    @click.group()
    def edh():
        pass

    admin = click.Group(name="admin")
    catalog = click.Group(name="catalog")
    catalog.add_command(click.Command(name="plan"))
    admin.add_command(catalog)
    edh.add_command(admin)
    cca.register(edh)
    assert set(edh.commands["admin"].commands["catalog"].commands) == {"plan", "images"}
    fresh = click.Group(name="edh")
    cca.register(fresh)
    assert "images" in fresh.commands["admin"].commands["catalog"].commands


def test_the_job_layer_files_exist_and_the_shim_is_posix_sh():
    for name in ("pai_run.py", "pai-run.sh", "Containerfile", "buildspec.yml", "README.md"):
        assert (JOB_LAYER / name).is_file(), name
    shim = (JOB_LAYER / "pai-run.sh").read_text()
    assert shim.startswith("#!/bin/sh\n") and "@@PYTHON@@" in shim and "@@ORIGINAL@@" in shim
    if shutil.which("shellcheck"):
        rendered = cca.render_shim(shim.encode(), "/usr/bin/python3", ["/opt/ml/code/entrypoint.sh"]).decode()
        for text in (shim, rendered):
            out = subprocess.run(["shellcheck", "-s", "sh", "-"], input=text, capture_output=True, text=True,
                                 timeout=60)
            assert out.returncode == 0, out.stdout


def test_the_buildspec_runs_the_same_command_and_never_holds_a_secret():
    text = (JOB_LAYER / "buildspec.yml").read_text()
    assert "pai edh admin catalog images" in text and "--build" in text and "--write-lock" in text
    for marker in ("password", "secret", "AKIA", "aws_access_key"):
        assert marker not in text.lower().replace("never commit it", "")
    if shutil.which("python3"):
        try:
            import yaml  # noqa: F401 - optional; PyYAML may be absent in this environment
        except ImportError:
            return
        import yaml

        doc = yaml.safe_load(text)
        assert doc["version"] == 0.2 and "build" in doc["phases"]
