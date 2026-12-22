"""cosmos3-job: the entrypoint of the Cosmos 3 Nano job image of the EDH job catalog (image key cosmos3-job).

    cosmos3-job generate     the image CMD: one video-to-video clip (catalog entry cosmos3-nano-generate)
    cosmos3-job self-check   the build gate: tools, pins and the run contract's S3 client (no GPU, no AWS calls)

`generate` follows PAI's validated Cosmos 3 Nano pipeline (cosmos-on-aws/cosmos3-job.yaml), changed for a catalog
job: the weights come only from the staged offline bundle, which is streamed from S3, checked against its SHA-256 and
unpacked in one pass under /scratch; vLLM-Omni listens on 127.0.0.1 only; every user value is sent as a plain form
field; the outputs have fixed names under the run's own prefix; and the job ends with one result line.

Lines for the catalog and for people reading the log:
    COSMOS3_PROGRESS <n>/<total> <stage>
    COSMOS3_ERROR code=<n> reason=<slug> message=<JSON string>
    COSMOS3_RESULT <one-line JSON>   (always the last line; the same document as <out>/result.json)
The server's own lines start with "[vllm] ", so server output (which can echo the prompt) never looks like these.

Runs with the base image's Python 3.12 (standard library plus the base's boto3, which the run contract uses too).
"""

import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time

PINS = os.environ.get("COSMOS3_PINS", "/etc/cosmos3-job/versions.env")
WORK = os.environ.get("COSMOS3_WORK", "/scratch/cosmos3")
OUT = os.path.join(WORK, "out")
IO = os.path.join(WORK, "io")
MODEL_DIR = os.path.join(WORK, "cosmos3-nano")
HF_HOME = os.path.join(WORK, "hf-cache")
NEXT = os.path.join(WORK, "bundle.next")
HOST = "127.0.0.1"
PORT = int(os.environ.get("COSMOS3_PORT", "8000"))
VLLM = os.environ.get("COSMOS3_VLLM", "vllm")
BASE_PYTHON = os.environ.get("COSMOS3_BASE_PYTHON", "python3")  # the base image's Python (torch, vLLM)
MIN_GPU_MIB = 45056      # 44 GiB: Nano peaks at 43.5 GB on an L40S even with VAE tiling (cosmos3-job.yaml)
MAX_INPUT_BYTES = 2 << 30
MAX_PROMPT = 2000
S3_URI = re.compile(r"^s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/(\S+)$")
NEGATIVE_PROMPT = ("blurry, distorted, low quality, jittery, jerky motion, sudden acceleration, deformed hands, "
                   "fused fingers, extra fingers, floating objects, deforming box, slipping grasp, camera shake, "
                   "camera movement, scene cuts, flicker")
# PAI's validated request (cosmos-on-aws/cosmos3-job.yaml): 189 frames at 1280x720 and 24 fps.
REQUEST = {"size": "1280x720", "num_frames": "189", "fps": "24", "guidance_scale": "6.0",
           "max_sequence_length": "4096", "flow_shift": "10.0",
           "extra_params": json.dumps({"condition_frame_indexes_vision": [0, 1], "condition_video_keep": "first"},
                                      separators=(",", ":"))}
GUARDRAILS = (("nvidia--Cosmos-1.0-Guardrail", "COSMOS_GUARDRAIL_REVISION", ("config.json",)),
              ("nvidia--Cosmos-Guardrail1", "COSMOS_GUARDRAIL1_REVISION",
               ("video_content_safety_filter/safety_filter.pt",)),
              ("Qwen--Qwen3Guard-Gen-0.6B", "QWEN3_GUARD_REVISION", ("config.json", "model.safetensors")))
MODEL_FILES = ("config.json", "model.safetensors.index.json",
               "transformer/diffusion_pytorch_model.safetensors.index.json",
               "vae/diffusion_pytorch_model.safetensors")
TOTAL = 7


class Failure(Exception):
    def __init__(self, code, reason, message):
        super().__init__(message)
        self.code, self.reason, self.message = code, reason, message


def say(line):
    print(line, flush=True)


class Job:
    def __init__(self, env=None, s3=None):
        self.env = dict(os.environ if env is None else env)
        self.start = time.time()
        self.stage = "start"
        self.facts = {}
        self.done = False
        self.server = None
        self.gpu_peak = 0
        self._s3 = s3

    # ------------------------------------------------------------------------------------------- helpers
    def progress(self, n, stage):
        self.stage = stage
        say("COSMOS3_PROGRESS %d/%d %s" % (n, TOTAL, stage))

    def log(self, text):
        say("COSMOS3_JOB " + text)

    def s3(self):
        if self._s3 is None:
            self._s3 = BotoS3(self.env.get("AWS_REGION") or self.env.get("AWS_DEFAULT_REGION"))
        return self._s3

    def budget(self, cap):
        """Seconds a step may take: ``cap``, cut to what the run's budget leaves after the upload grace."""
        total = self.env.get("PAI_EDH_TIMEOUT_SECONDS", "")
        if total.isdigit():
            grace = min(600, max(120, int(total) // 10))
            left = int(self.start + int(total) - grace - 180 - time.time())
            cap = min(cap, left)
        return max(cap, 60)

    def pins(self):
        values = {}
        try:
            with open(PINS, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, value = line.split("=", 1)
                        values[key.strip()] = value.strip()
        except OSError as exc:
            raise Failure(20, "config", "cannot read the pins %s (%s)" % (PINS, exc))
        for _, key, _ in GUARDRAILS:
            if not re.match(r"^[0-9a-f]{40}$", values.get(key, "")):
                raise Failure(20, "config", "%s in %s is not a 40-hex commit" % (key, PINS))
        return values

    # ----------------------------------------------------------------------------------------- 1 preflight
    def preflight(self):
        self.progress(1, "preflight")
        for path in (OUT, IO):
            try:
                os.makedirs(path, exist_ok=True)
            except OSError as exc:
                raise Failure(26, "scratch", "cannot write %s (%s)" % (path, exc))
        self.revisions = self.pins()
        env = self.env
        self.log("start run_id=%s backend=%s entry=%s" % (env.get("PAI_RUN_ID", "none"), env.get("PAI_BACKEND", "none"),
                                                         env.get("PAI_EDH_PROFILE", "none")))
        if env.get("COSMOS_MODEL", "nano") != "nano":
            raise Failure(20, "config", "COSMOS_MODEL=%s is not supported: this image serves Cosmos 3 Nano on one GPU"
                          % env.get("COSMOS_MODEL"))
        if env.get("REQUIRE_LOCAL_WEIGHTS", "true") != "true":
            raise Failure(20, "config", "REQUIRE_LOCAL_WEIGHTS must be true: this image never downloads from Hugging Face")
        self.prompt = env.get("PROMPT", "")
        if not self.prompt.strip():
            raise Failure(20, "config", "PROMPT is required (--prompt)")
        if len(self.prompt) > MAX_PROMPT:
            raise Failure(20, "config", "PROMPT has %d characters; at most %d" % (len(self.prompt), MAX_PROMPT))
        self.seed = self._int("SEED", 100, 0, 2147483647)
        self.steps = self._int("NUM_INFERENCE_STEPS", 35, 10, 50)
        self.input_uri = env.get("INPUT_S3_URI", "")
        if not S3_URI.match(self.input_uri):
            raise Failure(21, "input", "INPUT_S3_URI must be s3://<bucket>/<key> (--input-clip)")
        self.output = env.get("OUTPUT_S3_PREFIX", "").rstrip("/")
        if self.output and not S3_URI.match(self.output):
            raise Failure(20, "config", "OUTPUT_S3_PREFIX is not an s3:// prefix")
        self.facts.update(seed=self.seed, steps=self.steps, prompt_chars=len(self.prompt), input=self.input_uri)
        self.log("prompt=%s seed=%d steps=%d input=%s" % (json.dumps(self.prompt), self.seed, self.steps,
                                                          self.input_uri))
        self.gpu_check()

    def _int(self, name, default, low, high):
        raw = self.env.get(name, "")
        if raw == "":
            return default
        if not re.match(r"^[0-9]{1,10}$", raw) or not low <= int(raw) <= high:
            raise Failure(20, "config", "%s must be an integer from %d to %d" % (name, low, high))
        return int(raw)

    def gpu_check(self):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                                  "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise Failure(27, "gpu", "nvidia-smi is missing or hangs: the container got no GPU")
        line = out.stdout.strip().splitlines()[0] if out.returncode == 0 and out.stdout.strip() else ""
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 3 or not parts[1].isdigit():
            raise Failure(27, "gpu", "nvidia-smi found no usable GPU")
        name, mem, driver = parts[0], int(parts[1]), parts[2]
        self.facts.update(gpu=name, gpu_memory_mib=mem, driver=driver)
        self.log("gpu name=%s memory_mib=%d driver=%s" % (json.dumps(name), mem, driver))
        if mem < MIN_GPU_MIB:
            raise Failure(27, "gpu", "the GPU has %d MiB; Cosmos 3 Nano needs at least %d MiB (44 GiB)" % (mem, MIN_GPU_MIB))
        # The image's CUDA must start on this node's driver: PAI does not pin the node AMI's driver.
        try:
            cuda = subprocess.run([BASE_PYTHON, "-c", "import torch; torch.zeros(1).cuda(); print(torch.version.cuda)"],
                                  capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            raise Failure(27, "gpu", "CUDA did not start within 5 minutes")
        if cuda.returncode != 0:
            tail = (cuda.stderr.strip().splitlines() or ["no output"])[-1]
            raise Failure(27, "gpu", "CUDA does not start with driver %s: %s" % (driver, tail[:300]))
        self.facts["cuda"] = cuda.stdout.strip()
        self.log("cuda runtime=%s driver=%s" % (self.facts["cuda"], driver))

    # ------------------------------------------------------------------------------------- 2 prepare input
    def prepare_input(self):
        """Before the large restore, so a wrong --input-clip fails in seconds."""
        self.progress(2, "prepare-input")
        bucket, key = S3_URI.match(self.input_uri).groups()
        try:
            size = self.s3().size(bucket, key)
        except Exception as exc:  # noqa: BLE001 - any client error is the reader's problem to see
            raise Failure(21, "input", "cannot read %s (%s): inputs must be in the entry's datasets scope"
                          % (self.input_uri, _short(exc)))
        if not 0 < size <= MAX_INPUT_BYTES:
            raise Failure(21, "input", "the clip has %d bytes; 1 byte to 2 GiB are accepted" % size)
        source = os.path.join(IO, "source")
        try:
            self.s3().download(bucket, key, source)
        except Exception as exc:  # noqa: BLE001
            raise Failure(21, "input", "download of %s failed (%s)" % (self.input_uri, _short(exc)))
        # Dataset clips are often AV1, which the model's OpenCV reads as 0 frames (cosmos3-job.yaml): decode them in
        # software and give the model an H.264 copy. That copy is also the reference.mp4 output.
        self.reference = os.path.join(IO, "reference.mp4")
        run = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", source, "-an",
                              "-c:v", "libx264", "-pix_fmt", "yuv420p", self.reference],
                             capture_output=True, text=True, timeout=900)
        if run.returncode != 0 or not _nonempty(self.reference):
            tail = (run.stderr.strip().splitlines() or ["no output"])[-1]
            raise Failure(21, "input", "not a decodable video: %s" % tail[:300])
        self.facts.update(input_bytes=size, reference_frames=video_frames(self.reference))
        self.log("reference ready bytes=%d frames=%s" % (size, self.facts["reference_frames"]))

    # ----------------------------------------------------------------------------------- 3 restore weights
    def restore_weights(self):
        self.progress(3, "restore-weights")
        uri = self.env.get("COSMOS_ARCHIVE_S3_URI", "")
        want = self.env.get("COSMOS_ARCHIVE_SHA256", "").lower()
        if not S3_URI.match(uri):
            raise Failure(22, "weights-config", "COSMOS_ARCHIVE_S3_URI is not set: stage the weights bundle and set the "
                          "adoption value cosmos3_nano_archive")
        if not re.match(r"^[0-9a-f]{64}$", want):
            raise Failure(22, "weights-config", "COSMOS_ARCHIVE_SHA256 is not 64 hex digits (adoption value "
                          "cosmos3_nano_sha256)")
        marker = os.path.join(WORK, "bundle.verified")
        if _read(marker) == want and not self.missing(MODEL_DIR, os.path.join(HF_HOME, "hub")):
            self.log("weights already restored and verified in %s" % MODEL_DIR)
            return
        bucket, key = S3_URI.match(uri).groups()
        try:
            size = self.s3().size(bucket, key)
        except Exception as exc:  # noqa: BLE001
            raise Failure(23, "weights-download", "cannot read %s (%s)" % (uri, _short(exc)))
        free = shutil.disk_usage(WORK).free
        if free < size + (8 << 30):
            raise Failure(26, "scratch", "/scratch has %d GiB free; the restore needs %d GiB"
                          % (free >> 30, (size >> 30) + 8))
        for path in (NEXT, MODEL_DIR, HF_HOME, marker):
            _remove(path)
        os.makedirs(NEXT)
        self.log("restoring weights uri=%s bytes=%d (one pass: S3, SHA-256, unpack)" % (uri, size))
        began = time.time()
        digest = hashlib.sha256()
        try:
            body = self.s3().stream(bucket, key)
            reader = HashingReader(body, digest)
            # Large reads and copies: the archive is about 54 GiB. filter="data" refuses absolute paths, links that
            # leave the folder, and device files.
            with tarfile.open(fileobj=reader, mode="r|", bufsize=8 << 20, copybufsize=8 << 20) as archive:
                archive.extractall(NEXT, filter="data")
            reader.drain()          # the tar's end padding counts towards the checksum too
        except Failure:
            raise
        except Exception as exc:  # noqa: BLE001 - network, disk full, a damaged or unsafe archive
            _remove(NEXT)
            raise Failure(23, "weights-download", "restore failed (%s)" % _short(exc))
        got = digest.hexdigest()
        # Nothing unpacked is moved, read or served before the digest matches.
        if got != want:
            _remove(NEXT)
            raise Failure(24, "weights-checksum", "the bundle's SHA-256 is %s, expected %s" % (got, want))
        missing = self.missing(NEXT, os.path.join(NEXT, "hf-cache", "hub"))
        if missing:
            _remove(NEXT)
            raise Failure(25, "weights-layout", "the bundle lacks %s" % missing)
        os.rename(os.path.join(NEXT, "hf-cache"), HF_HOME)
        os.rename(NEXT, MODEL_DIR)
        for repo, pin, _ in GUARDRAILS:     # offline resolution of the pinned revisions (cosmos3-job.yaml)
            refs = os.path.join(HF_HOME, "hub", "models--" + repo, "refs")
            os.makedirs(refs, exist_ok=True)
            with open(os.path.join(refs, "main"), "w", encoding="ascii") as handle:
                handle.write(self.revisions[pin])
        with open(marker, "w", encoding="ascii") as handle:
            handle.write(want)
        seconds = int(time.time() - began)
        self.facts.update(bundle_bytes=size, restore_s=seconds)
        self.log("weights restored and verified seconds=%d sha256=%s" % (seconds, want))

    def missing(self, model_dir, hub):
        for name in MODEL_FILES:
            if not _nonempty(os.path.join(model_dir, name)):
                return name
        for repo, pin, files in GUARDRAILS:
            for name in files:
                path = os.path.join(hub, "models--" + repo, "snapshots", self.revisions[pin], name)
                if not _nonempty(path):
                    return "hf-cache/hub/models--%s/snapshots/%s/%s" % (repo, self.revisions[pin], name)
        return None

    # -------------------------------------------------------------------------------------- 4 start server
    def start_server(self):
        self.progress(4, "start-server")
        env = dict(self.env, HF_HOME=HF_HOME, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        args = [VLLM, "serve", MODEL_DIR, "--omni", "--vae-use-tiling", "--init-timeout", "2400",
                "--stage-init-timeout", "1800", "--host", HOST, "--port", str(PORT)]
        # --vae-use-tiling is required on 48 GB GPUs (cosmos-on-aws/README.md). HOST: nothing outside the pod.
        self.log("starting vLLM-Omni model=%s host=%s port=%d" % (MODEL_DIR, HOST, PORT))
        began = time.time()
        deadline = began + self.budget(1800)
        try:
            self.server = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           text=True, errors="replace", start_new_session=True)
        except OSError as exc:
            raise Failure(28, "server-start", "cannot start vLLM-Omni (%s)" % exc)
        threading.Thread(target=_prefix_lines, args=(self.server.stdout,), daemon=True).start()
        while True:
            if self.server.poll() is not None:
                code = self.server.returncode
                self.server = None
                raise Failure(28, "server-start", "vLLM-Omni exited with status %s while starting (see the [vllm] "
                              "lines)" % code)
            if self.ready():
                break
            if time.time() > deadline:
                raise Failure(29, "server-ready", "vLLM-Omni was not ready after %d s" % (time.time() - began))
            time.sleep(10)
        self.facts["ready_s"] = int(time.time() - began)
        self.log("server ready seconds=%d" % self.facts["ready_s"])
        open_ = [addr for addr, loop in tcp_listeners() if not loop]
        self.facts["open_listeners"] = len(open_)
        for addr in open_:
            say("COSMOS3_WARN listener %s is not on loopback; the pod admits no ingress" % addr)

    def ready(self):
        try:
            status, body = http_json("GET", "/v1/models", timeout=5)
        except OSError:
            return False
        if status != 200 or not isinstance(body, dict):
            return False
        ids = [str(m.get("id", "")) for m in body.get("data", []) if isinstance(m, dict)]
        return any(i == MODEL_DIR or i.rstrip("/").endswith("/cosmos3-nano") for i in ids)

    def stop_server(self):
        proc, self.server = self.server, None
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(30)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()

    # ------------------------------------------------------------------------------------------ 5 generate
    def generate(self):
        self.progress(5, "generate")
        began = time.time()
        deadline = began + self.budget(1500)
        fields = [("model", MODEL_DIR), ("prompt", self.prompt), ("negative_prompt", NEGATIVE_PROMPT)]
        fields += list(REQUEST.items())
        fields += [("num_inference_steps", str(self.steps)), ("seed", str(self.seed))]
        try:
            status, body = post_multipart("/v1/videos", fields, ("input_reference", self.reference, "video/mp4"))
        except OSError as exc:
            raise Failure(30, "request", "POST /v1/videos failed (%s)" % exc)
        video_id = body.get("id") if isinstance(body, dict) else None
        if status // 100 != 2 or not isinstance(video_id, str) or not re.match(r"^[A-Za-z0-9_.-]{1,128}$", video_id):
            raise Failure(30, "request", "POST /v1/videos answered HTTP %d: %s" % (status, str(body)[:300]))
        self.log("video id=%s size=%s frames=%s fps=%s steps=%d seed=%d" % (video_id, REQUEST["size"],
                                                                          REQUEST["num_frames"], REQUEST["fps"],
                                                                          self.steps, self.seed))
        failures, state = 0, "unknown"
        while True:
            try:
                status, doc = http_json("GET", "/v1/videos/" + video_id, timeout=10)
                ok = status == 200 and isinstance(doc, dict)
            except OSError:
                ok = False
            if ok:
                failures, state = 0, str(doc.get("status", "unknown"))
                self.log("status=%s progress=%s elapsed_s=%d" % (state, doc.get("progress"), time.time() - began))
                if state == "completed":
                    break
                if state in ("failed", "cancelled"):
                    raise Failure(31, "generation-failed", "the server reports %s: %s" % (state, str(doc.get("error"))[:300]))
            else:
                failures += 1
                if failures >= 6:
                    raise Failure(31, "generation-failed", "the status endpoint failed 6 times in a row")
            if self.server is None or self.server.poll() is not None:
                raise Failure(31, "generation-failed", "vLLM-Omni exited during generation")
            if time.time() > deadline:
                raise Failure(32, "generation-timeout", "not completed after %d s (last status %s)"
                              % (time.time() - began, state))
            self.sample_gpu()
            time.sleep(10)
        target = os.path.join(OUT, "generated.mp4")
        try:
            download("/v1/videos/%s/content" % video_id, target)
        except OSError as exc:
            raise Failure(33, "output", "downloading the video failed (%s)" % exc)
        frames = video_frames(target)
        if not frames:
            raise Failure(33, "output", "the generated file is not a readable video")
        shutil.copyfile(self.reference, os.path.join(OUT, "reference.mp4"))
        self.facts.update(frames=frames, generate_s=int(time.time() - began), size=REQUEST["size"])
        self.log("generated seconds=%d frames=%d" % (self.facts["generate_s"], frames))

    def sample_gpu(self):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=20).stdout.strip().splitlines()
            if out and out[0].strip().isdigit():
                self.gpu_peak = max(self.gpu_peak, int(out[0].strip()))
        except (OSError, subprocess.TimeoutExpired):
            pass

    # -------------------------------------------------------------------------------------------- 6 upload
    def upload(self):
        self.progress(6, "upload")
        if not self.output:
            self.log("no OUTPUT_S3_PREFIX (a local run): the outputs stay in %s" % OUT)
            self.facts["outputs"] = OUT + "/"
            return
        bucket, prefix = S3_URI.match(self.output).groups()
        for name in ("generated.mp4", "reference.mp4"):
            try:
                self.s3().upload(os.path.join(OUT, name), bucket, "%s/%s" % (prefix, name), "video/mp4")
            except Exception as exc:  # noqa: BLE001
                raise Failure(34, "upload", "uploading %s failed (%s)" % (name, _short(exc)))
        self.facts["outputs"] = self.output + "/"
        self.log("uploaded to %s/" % self.output)

    # ---------------------------------------------------------------------------------------------- result
    def result(self, status, code, reason, message):
        if self.done:
            return
        self.done = True
        if status == "succeeded":
            summary = "%s frames at %s, %s steps, seed %s, generated in %s s" % (
                self.facts.get("frames"), REQUEST["size"], self.facts.get("steps"), self.facts.get("seed"),
                self.facts.get("generate_s"))
        else:
            summary = "%s (%s): %s" % (status, reason, message)
        doc = dict(self.facts, schema="pai.cosmos3-job.result/v1", status=status, code=code, reason=reason,
                   message=message, stage=self.stage, run_id=self.env.get("PAI_RUN_ID", ""), summary=summary[:200],
                   total_s=int(time.time() - self.start), gpu_mem_peak_mib=self.gpu_peak or None)
        text = json.dumps(doc, sort_keys=True, separators=(",", ":"))
        path = os.path.join(OUT, "result.json")
        try:
            os.makedirs(OUT, exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
            if status == "succeeded" and self.output:
                bucket, prefix = S3_URI.match(self.output).groups()
                self.s3().upload(path, bucket, prefix + "/result.json", "application/json")
        except Exception as exc:  # noqa: BLE001 - the result line below still tells the story
            say("COSMOS3_WARN result.json not stored (%s)" % _short(exc))
        say("COSMOS3_RESULT " + text)

    def run(self):
        try:
            self.preflight()
            self.prepare_input()
            self.restore_weights()
            self.start_server()
            self.generate()
            self.stop_server()
            self.upload()
            self.progress(7, "done")
            self.result("succeeded", 0, "ok", "generated.mp4 and reference.mp4 in %s" % (self.output or OUT))
            return 0
        except Failure as failure:
            say("COSMOS3_ERROR code=%d reason=%s message=%s" % (failure.code, failure.reason,
                                                                  json.dumps(failure.message)))
            self.stop_server()
            self.result("failed", failure.code, failure.reason, failure.message)
            return failure.code
        except Exception as exc:  # noqa: BLE001 - never end without a result line
            message = "%s in stage %s" % (_short(exc), self.stage)
            say("COSMOS3_ERROR code=70 reason=internal message=%s" % json.dumps(message))
            self.stop_server()
            self.result("failed", 70, "internal", message)
            return 70
        finally:
            self.stop_server()


# ------------------------------------------------------------------------------------------------- S3 client
class BotoS3:
    def __init__(self, region):
        import boto3
        from botocore.config import Config

        self.client = boto3.client("s3", region_name=region,
                                   config=Config(retries={"max_attempts": 10, "mode": "standard"}))

    def size(self, bucket, key):
        return int(self.client.head_object(Bucket=bucket, Key=key)["ContentLength"])

    def download(self, bucket, key, path):
        self.client.download_file(bucket, key, path)

    def stream(self, bucket, key):
        return self.client.get_object(Bucket=bucket, Key=key)["Body"]

    def upload(self, path, bucket, key, content_type):
        self.client.upload_file(path, bucket, key, ExtraArgs={"ContentType": content_type})


class HashingReader:
    """A file-like reader that hashes every byte it passes on."""

    def __init__(self, body, digest):
        self.body, self.digest = body, digest

    def read(self, size=-1):
        block = self.body.read(size if size and size > 0 else 8 << 20)
        if block:
            self.digest.update(block)
        return block

    def drain(self):
        while self.read(8 << 20):
            pass


# ---------------------------------------------------------------------------------------- local HTTP (vLLM)
def http_json(method, path, timeout):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    try:
        conn.request(method, path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        raw = resp.read(1 << 20)
        try:
            return resp.status, json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return resp.status, raw.decode("utf-8", "replace")
    finally:
        conn.close()


def post_multipart(path, fields, file_part):
    """POST multipart/form-data: every value is a plain text field (never a file read), plus one file."""
    boundary = "cosmos3-" + secrets.token_hex(16)
    head = b""
    for name, value in fields:
        head += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n" % (boundary, name)).encode()
        head += str(value).encode("utf-8") + b"\r\n"
    name, filename, content_type = file_part
    head += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"reference.mp4\"\r\n"
             "Content-Type: %s\r\n\r\n" % (boundary, name, content_type)).encode()
    tail = ("\r\n--%s--\r\n" % boundary).encode()
    length = len(head) + os.path.getsize(filename) + len(tail)
    conn = http.client.HTTPConnection(HOST, PORT, timeout=600)
    try:
        conn.putrequest("POST", path)
        conn.putheader("Content-Type", "multipart/form-data; boundary=" + boundary)
        conn.putheader("Content-Length", str(length))
        conn.putheader("Accept", "application/json")
        conn.endheaders()
        conn.send(head)
        with open(filename, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                conn.send(block)
        conn.send(tail)
        resp = conn.getresponse()
        raw = resp.read(1 << 20)
        try:
            return resp.status, json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return resp.status, raw.decode("utf-8", "replace")
    finally:
        conn.close()


def download(path, target):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=600)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        if resp.status != 200:
            raise OSError("HTTP %d" % resp.status)
        with open(target, "wb") as handle:
            for block in iter(lambda: resp.read(1 << 20), b""):
                handle.write(block)
    finally:
        conn.close()


# --------------------------------------------------------------------------------------------- small helpers
def _prefix_lines(stream):
    for line in stream:
        sys.stdout.write("[vllm] " + line if line.endswith("\n") else "[vllm] " + line + "\n")
        sys.stdout.flush()


def video_frames(path):
    """The number of video frames, or 0 when the file holds no readable video stream."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                              "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    value = out.stdout.strip().split(",")[0] if out.returncode == 0 else ""
    return int(value) if value.isdigit() else 0


def tcp_listeners(proc="/proc/net"):
    """(address, is_loopback) for every listening TCP socket of this network namespace."""
    import ipaddress

    found = []
    for name, width in (("tcp", 4), ("tcp6", 16)):
        try:
            with open(os.path.join(proc, name), encoding="ascii") as handle:
                rows = handle.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if len(cols) < 4 or cols[3] != "0A":
                continue
            hexaddr, hexport = cols[1].split(":")
            raw = bytes.fromhex(hexaddr)
            ip = ipaddress.ip_address(b"".join(raw[i:i + 4][::-1] for i in range(0, width, 4)))
            mapped = getattr(ip, "ipv4_mapped", None)
            found.append(("%s:%d" % (ip, int(hexport, 16)), ip.is_loopback or bool(mapped and mapped.is_loopback)))
    return found


def _nonempty(path):
    return os.path.isfile(path) and os.path.getsize(path) > 0


def _read(path):
    try:
        with open(path, encoding="ascii") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.lexists(path):
        os.remove(path)


def _short(exc):
    return ("%s: %s" % (type(exc).__name__, exc))[:300]


# ------------------------------------------------------------------------------------------------ self-check
def self_check():
    """The build gate. Prints one COSMOS3_SELFCHECK line per check; exit 0 when every check passes."""
    checks = []

    def check(name, ok):
        checks.append(ok)
        say("COSMOS3_SELFCHECK %s %s" % (name, "ok" if ok else "fail"))

    def runs(args, needle=None):
        try:
            out = subprocess.run(args, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return out.returncode == 0 and (needle is None or re.search(needle, out.stdout + out.stderr) is not None)

    try:
        Job().pins()
        check("pins", True)
    except Failure:
        check("pins", False)
    check("python", sys.version_info >= (3, 8))
    # The run contract runs this Python isolated (-I): boto3 must import there and support conditional puts.
    check("boto3-isolated-conditional-puts", runs([sys.executable, "-I", "-c", (
        "import botocore.session as s; m = s.get_session().get_service_model('s3');"
        "assert 'IfNoneMatch' in m.operation_model('PutObject').input_shape.members; import boto3")]))
    check("ffmpeg-libx264", runs(["ffmpeg", "-hide_banner", "-encoders"], r"libx264"))
    check("ffmpeg-av1-decoder", runs(["ffmpeg", "-hide_banner", "-decoders"], r"libdav1d|libaom-av1"))
    check("ffprobe", shutil.which("ffprobe") is not None)
    check("vllm", shutil.which(VLLM) is not None)
    check("vllm-omni-and-guardrails", runs([BASE_PYTHON, "-c", "import torch, vllm, vllm_omni, cosmos_guardrail"]))
    ok = all(checks)
    say("COSMOS3_SELFCHECK result %s" % ("ok" if ok else "fail"))
    return 0 if ok else 1


def main(argv):
    mode = argv[1] if len(argv) > 1 else "generate"
    if mode == "self-check":
        return self_check()
    job = Job()
    if mode != "generate":
        say("COSMOS3_ERROR code=20 reason=config message=%s" % json.dumps("unknown mode %s: generate or self-check" % mode))
        return 20

    def on_signal(signum, _frame):   # pai-run forwards SIGTERM on a cancel and at its soft deadline
        name = signal.Signals(signum).name
        say("COSMOS3_WARN received %s in stage %s; stopping" % (name, job.stage))
        job.stop_server()
        job.result("stopped", 128 + signum, "signal", "stopped by %s in stage %s" % (name, job.stage))
        os._exit(128 + signum)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    return job.run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
