"""Offline tests of the cosmos3-job image (edh-on-aws/catalog/images/cosmos3-job): the entrypoint against a fake
vLLM-Omni server on 127.0.0.1, fake GPU and video tools and an in-memory S3, plus the pins and the weights build.
No GPU, no Docker, no AWS."""

import hashlib
import importlib.util
import io
import json
import os
import re
import socket
import stat
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
IMAGE = ROOT / "edh-on-aws" / "catalog" / "images" / "cosmos3-job"
PINS = {"COSMOS3_NANO_REVISION": "2" * 40, "COSMOS_GUARDRAIL_REVISION": "a" * 40,
        "COSMOS_GUARDRAIL1_REVISION": "b" * 40, "QWEN3_GUARD_REVISION": "c" * 40}


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tool(folder, name, body):
    path = folder / name
    path.write_text("#!%s\n%s" % (sys.executable, body))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


FAKE_VLLM = r'''
import http.server, json, os, sys
args = sys.argv[1:]
assert args[0] == "serve" and "--omni" in args and "--vae-use-tiling" in args, args
host, port = args[args.index("--host") + 1], int(args[args.index("--port") + 1])
assert host == "127.0.0.1", host
model, log = args[1], os.environ["FAKE_VLLM_LOG"]
mode = os.environ.get("FAKE_VLLM_MODE", "ok")

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, code, doc):
        raw = json.dumps(doc).encode(); self.send_response(code)
        self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        if self.path == "/v1/models": return self.reply(200, {"data": [{"id": model}]})
        if self.path == "/v1/videos/vid-1":
            return self.reply(200, {"status": "failed" if mode == "fail" else "completed", "progress": 100})
        if self.path == "/v1/videos/vid-1/content":
            raw = b"GENERATED-VIDEO"; self.send_response(200)
            self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw); return
        self.reply(404, {})
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        with open(log, "wb") as handle: handle.write(self.headers["Content-Type"].encode() + b"\n" + body)
        self.reply(200, {"id": "vid-1"})

print("INFO serving on %s:%d" % (host, port), flush=True)
http.server.HTTPServer((host, port), H).serve_forever()
'''


class FakeS3:
    def __init__(self, objects):
        self.objects = dict(objects)
        self.uploads = {}

    def size(self, bucket, key):
        return len(self.objects[(bucket, key)])

    def download(self, bucket, key, path):
        Path(path).write_bytes(self.objects[(bucket, key)])

    def stream(self, bucket, key):
        return io.BytesIO(self.objects[(bucket, key)])

    def upload(self, path, bucket, key, content_type):
        self.uploads[(bucket, key)] = (Path(path).read_bytes(), content_type)


def bundle_bytes(pins, drop=None, extra=None):
    """A tiny bundle with the layout the job checks."""
    files = {"config.json": b"{}", "model.safetensors.index.json": b"{}",
             "transformer/diffusion_pytorch_model.safetensors.index.json": b"{}",
             "vae/diffusion_pytorch_model.safetensors": b"VAE"}
    hub = "hf-cache/hub/"
    files[hub + "models--nvidia--Cosmos-1.0-Guardrail/snapshots/%s/config.json" % pins["COSMOS_GUARDRAIL_REVISION"]] = b"{}"
    files[hub + "models--nvidia--Cosmos-Guardrail1/snapshots/%s/video_content_safety_filter/safety_filter.pt"
          % pins["COSMOS_GUARDRAIL1_REVISION"]] = b"PT"
    for name in ("config.json", "model.safetensors"):
        files[hub + "models--Qwen--Qwen3Guard-Gen-0.6B/snapshots/%s/%s" % (pins["QWEN3_GUARD_REVISION"], name)] = b"Q"
    if drop:
        files.pop(drop)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo("./" + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        if extra:
            extra(archive)
    return out.getvalue()


@pytest.fixture
def job_env(tmp_path, monkeypatch):
    mod = load("cosmos3_job_under_test", IMAGE / "cosmos3_job.py")
    work = tmp_path / "scratch"
    pins = tmp_path / "versions.env"
    pins.write_text("".join("%s=%s\n" % kv for kv in PINS.items()))
    bins = tmp_path / "bin"
    bins.mkdir()
    tool(bins, "nvidia-smi", "import os, sys\n"
         "q = [a for a in sys.argv if a.startswith('--query-gpu=')][0]\n"
         "print('512' if 'memory.used' in q else 'NVIDIA L40S, %s, 580.95.05' % os.environ.get('FAKE_GPU_MIB', '46068'))\n")
    tool(bins, "ffmpeg", "import shutil, sys\nshutil.copyfile(sys.argv[sys.argv.index('-i') + 1], sys.argv[-1])\n")
    tool(bins, "ffprobe", "print('189')\n")
    base_python = tool(bins, "base-python", "print('13.0')\n")
    vllm = tool(bins, "vllm", FAKE_VLLM)
    monkeypatch.setenv("PATH", "%s%s%s" % (bins, os.pathsep, os.environ["PATH"]))
    port = free_port()
    for name, value in {"PINS": str(pins), "WORK": str(work), "OUT": str(work / "out"), "IO": str(work / "io"),
                        "MODEL_DIR": str(work / "cosmos3-nano"), "HF_HOME": str(work / "hf-cache"),
                        "NEXT": str(work / "bundle.next"), "PORT": port, "VLLM": str(vllm),
                        "BASE_PYTHON": str(base_python)}.items():
        monkeypatch.setattr(mod, name, value)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None if s >= 10 else None)
    archive = bundle_bytes(PINS)
    env = {"PROMPT": "@/var/run/secrets/token <stays a plain prompt>", "SEED": "7",
           "INPUT_S3_URI": "s3://datasets/groot-data/clip.mp4",
           "COSMOS_ARCHIVE_S3_URI": "s3://datasets/cosmos3-assets/archives/b.tar",
           "COSMOS_ARCHIVE_SHA256": hashlib.sha256(archive).hexdigest(),
           "OUTPUT_S3_PREFIX": "s3://outputs/edh-runs/cosmos3-nano-generate/run-1",
           "PAI_RUN_ID": "run-1", "FAKE_VLLM_LOG": str(tmp_path / "request.bin"),
           "PATH": os.environ["PATH"]}
    s3 = FakeS3({("datasets", "groot-data/clip.mp4"): b"CLIP",
                 ("datasets", "cosmos3-assets/archives/b.tar"): archive})
    return mod, env, s3, tmp_path


def run(mod, env, s3, capsys, **changes):
    env = dict(env, **changes)
    for key in ("FAKE_VLLM_LOG", "FAKE_VLLM_MODE", "FAKE_GPU_MIB"):
        if key in env:
            os.environ[key] = env[key]
    code = mod.Job(env=env, s3=s3).run()
    lines = capsys.readouterr().out.splitlines()
    result = [line for line in lines if line.startswith("COSMOS3_RESULT ")]
    assert len(result) == 1, lines
    return code, json.loads(result[0][len("COSMOS3_RESULT "):]), lines


def test_a_run_generates_uploads_and_ends_with_one_result_line(job_env, capsys):
    mod, env, s3, tmp = job_env
    code, result, lines = run(mod, env, s3, capsys)
    assert code == 0, lines
    assert result["status"] == "succeeded" and result["frames"] == 189 and result["seed"] == 7
    assert result["summary"].startswith("189 frames at 1280x720, 35 steps, seed 7")
    assert lines[-1].startswith("COSMOS3_RESULT ")
    progress = [line.split()[1] for line in lines if line.startswith("COSMOS3_PROGRESS ")]
    assert progress == ["%d/7" % n for n in range(1, 8)]
    keys = {key for _, key in s3.uploads}
    assert keys == {"edh-runs/cosmos3-nano-generate/run-1/%s" % n for n in ("generated.mp4", "reference.mp4", "result.json")}
    assert s3.uploads[("outputs", "edh-runs/cosmos3-nano-generate/run-1/generated.mp4")] == (b"GENERATED-VIDEO", "video/mp4")
    # The guardrail revisions resolve offline.
    refs = Path(mod.HF_HOME) / "hub" / "models--nvidia--Cosmos-Guardrail1" / "refs" / "main"
    assert refs.read_text() == PINS["COSMOS_GUARDRAIL1_REVISION"]
    assert all(line.startswith("[vllm] ") for line in lines if "serving on" in line)


def test_every_user_value_is_a_plain_form_field(job_env, capsys):
    mod, env, s3, tmp = job_env
    assert run(mod, env, s3, capsys)[0] == 0
    raw = (tmp / "request.bin").read_bytes()
    boundary = re.search(rb"boundary=(\S+)", raw.split(b"\n", 1)[0]).group(1)
    parts = raw.split(b"--" + boundary)
    prompt = [p for p in parts if b'name="prompt"' in p][0]
    assert prompt.split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n") == env["PROMPT"].encode()
    assert b"filename=" not in prompt
    reference = [p for p in parts if b'name="input_reference"' in p][0]
    assert b'filename="reference.mp4"' in reference and reference.rstrip(b"\r\n").endswith(b"CLIP")
    fields = {re.search(rb'name="([a-z_]+)"', p).group(1).decode() for p in parts if b"name=" in p}
    assert {"model", "num_frames", "fps", "size", "num_inference_steps", "seed", "extra_params"} <= fields


def test_a_wrong_checksum_uses_nothing_it_unpacked(job_env, capsys):
    mod, env, s3, tmp = job_env
    code, result, _ = run(mod, env, s3, capsys, COSMOS_ARCHIVE_SHA256="0" * 64)
    assert (code, result["reason"]) == (24, "weights-checksum")
    assert not Path(mod.MODEL_DIR).exists() and not Path(mod.NEXT).exists()


def test_a_bundle_without_a_required_file_is_refused(job_env, capsys):
    mod, env, s3, tmp = job_env
    archive = bundle_bytes(PINS, drop="vae/diffusion_pytorch_model.safetensors")
    s3.objects[("datasets", "cosmos3-assets/archives/b.tar")] = archive
    code, result, _ = run(mod, env, s3, capsys, COSMOS_ARCHIVE_SHA256=hashlib.sha256(archive).hexdigest())
    assert (code, result["reason"]) == (25, "weights-layout")
    assert "vae/diffusion_pytorch_model.safetensors" in result["message"]


def test_a_bundle_that_escapes_its_folder_is_refused(job_env, capsys):
    mod, env, s3, tmp = job_env

    def escape(archive):
        info = tarfile.TarInfo("../outside.txt")
        info.size = 1
        archive.addfile(info, io.BytesIO(b"x"))

    archive = bundle_bytes(PINS, extra=escape)
    s3.objects[("datasets", "cosmos3-assets/archives/b.tar")] = archive
    code, result, _ = run(mod, env, s3, capsys, COSMOS_ARCHIVE_SHA256=hashlib.sha256(archive).hexdigest())
    assert (code, result["reason"]) == (23, "weights-download")
    assert not (Path(mod.WORK).parent / "outside.txt").exists()


@pytest.mark.parametrize("changes, code, reason", [
    ({"PROMPT": ""}, 20, "config"),
    ({"PROMPT": "x" * 2001}, 20, "config"),
    ({"SEED": "-1"}, 20, "config"),
    ({"COSMOS_MODEL": "super"}, 20, "config"),
    ({"REQUIRE_LOCAL_WEIGHTS": "false"}, 20, "config"),
    ({"INPUT_S3_URI": "https://example.com/clip.mp4"}, 21, "input"),
    ({"INPUT_S3_URI": "s3://datasets/groot-data/missing.mp4"}, 21, "input"),
    ({"COSMOS_ARCHIVE_S3_URI": ""}, 22, "weights-config"),
    ({"COSMOS_ARCHIVE_SHA256": "abc"}, 22, "weights-config"),
    ({"FAKE_GPU_MIB": "24576"}, 27, "gpu"),
    ({"FAKE_VLLM_MODE": "fail"}, 31, "generation-failed"),
])
def test_each_failure_has_its_own_exit_code_and_reason(job_env, capsys, changes, code, reason):
    mod, env, s3, tmp = job_env
    got, result, lines = run(mod, env, s3, capsys, **changes)
    assert (got, result["reason"], result["status"]) == (code, reason, "failed"), lines
    assert any(line.startswith("COSMOS3_ERROR code=%d reason=%s " % (code, reason)) for line in lines)
    os.environ.pop("FAKE_VLLM_MODE", None)
    os.environ.pop("FAKE_GPU_MIB", None)


def test_a_local_run_keeps_its_outputs(job_env, capsys):
    mod, env, s3, tmp = job_env
    code, result, _ = run(mod, dict(env, OUTPUT_S3_PREFIX=""), s3, capsys)
    assert code == 0 and not s3.uploads
    assert (Path(mod.OUT) / "generated.mp4").read_bytes() == b"GENERATED-VIDEO"
    assert json.loads((Path(mod.OUT) / "result.json").read_text())["status"] == "succeeded"


def test_the_pins_match_the_validated_cosmos_pipeline():
    pins = dict(line.split("=", 1) for line in (IMAGE / "versions.env").read_text().splitlines()
                if line and not line.startswith("#"))
    upstream = (ROOT / "cosmos-on-aws" / "cosmos3-job.yaml").read_text()
    for key in ("COSMOS_GUARDRAIL_REVISION", "COSMOS_GUARDRAIL1_REVISION", "QWEN3_GUARD_REVISION"):
        assert re.match(r"^[0-9a-f]{40}$", pins[key])
        assert '%s="%s"' % (key, pins[key]) in upstream
    assert re.match(r"^[0-9a-f]{40}$", pins["COSMOS3_NANO_REVISION"])
    assert re.match(r"^docker\.io/vllm/vllm-omni@sha256:[0-9a-f]{64}$", pins["BASE_SOURCE"])
    assert re.match(r"^sha256:[0-9a-f]{64}$", pins["BASE_PLATFORM_DIGEST"])


def test_the_job_and_the_weights_build_check_the_same_files():
    job = load("cosmos3_job_files", IMAGE / "cosmos3_job.py")
    stage = load("stage_weights_files", IMAGE / "stage_weights.py")
    assert tuple(job.MODEL_FILES) == tuple(stage.REQUIRED_MODEL)
    from_job = {repo.replace("--", "/", 1): files for repo, _, files in job.GUARDRAILS}
    assert from_job == {repo: tuple(files) for repo, files in stage.REQUIRED_GUARDRAIL.items()}
    assert [key for _, key, _ in job.GUARDRAILS] == [key for _, key in stage.GUARDRAILS]


def test_the_image_contract_matches_the_catalog():
    catalog = (ROOT / "edh-on-aws" / "catalog" / "catalog.yaml").read_text()
    block = catalog.split("  cosmos3-job:", 1)[1].split("\n  ", 4)
    assert 'repository: "{project}/cosmos3"' in catalog.split("  cosmos3-job:", 1)[1]
    assert "tag_pattern: '^cosmos3-job-[0-9a-f]{12}$'" in catalog
    dockerfile = (IMAGE / "Dockerfile").read_text()
    assert 'ENTRYPOINT ["/usr/bin/python3", "/opt/pai-cosmos/cosmos3_job.py"]' in dockerfile
    assert 'CMD ["generate"]' in dockerfile and "ai.pai.feature.cosmos3-job=v1" in dockerfile
    assert "EXPOSE" not in "\n".join(l for l in dockerfile.splitlines() if not l.startswith("#"))
    build = (IMAGE / "build.sh").read_text()
    assert "TAG=cosmos3-job-" in build and block


def test_the_weights_build_installs_only_hashed_packages():
    spec = (IMAGE / "weights.buildspec.yml.tftpl").read_text()
    assert "--require-hashes" in spec and "--no-deps" in spec
    lock = (IMAGE / "stage-weights.requirements.txt").read_text()
    packages = re.findall(r"^([a-z0-9_.-]+)==", lock, flags=re.M)
    assert "huggingface-hub" in packages
    for block in re.split(r"\n(?=[a-z0-9_.-]+==)", lock.split("\n", 4)[-1]):
        if "==" in block:
            assert "--hash=sha256:" in block, block
