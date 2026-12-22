"""Stage the offline weights bundle of the Cosmos 3 Nano catalog entry (cosmos3-nano-generate), once.

Runs in the weights build that edh-on-aws/infra creates with `cosmos3_weights_build = true` (AWS CodeBuild, no GPU),
or on any Linux machine with Python 3.10+, the AWS CLI v2, about 130 GB of free disk and AWS credentials that may read
the Hugging Face token secret and write the archive prefix. It:

1. reads the Hugging Face token from Secrets Manager (HF_TOKEN_SECRET_ID; the value is never printed),
2. checks that the token may read every pinned repository revision; a gated repository whose licence the token's
   account has not accepted stops the build with the link to accept it,
3. downloads Cosmos 3 Nano (plain files at the archive root) and the three pinned guardrail models (Hugging Face
   cache layout under hf-cache/hub/), at the revisions of versions.env,
4. checks the files the job checks before it serves (cosmos3_job.py) and every file's size against Hugging Face,
5. packs one uncompressed, reproducible tar (same revisions, same bytes, same SHA-256),
6. uploads it with its SHA-256 in the object metadata, plus a manifest, unless the same archive is already there,
7. prints the two adoption values for edh-on-aws/infra:
       COSMOS3_STAGED cosmos3_nano_archive=s3://... cosmos3_nano_sha256=<64 hex> bytes=<n>

Environment: HF_TOKEN_SECRET_ID (secret ARN or name), COSMOS3_STAGE_S3_PREFIX (s3://<bucket>/<prefix>),
COSMOS3_STAGE_DIR (work folder, default /tmp/cosmos3-stage), COSMOS3_PINS (default: versions.env next to this file).
Exit codes: 0 staged; 2 configuration; 3 licence or token; 4 download; 5 check; 6 upload.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PINS = os.environ.get("COSMOS3_PINS", os.path.join(HERE, "versions.env"))
WORK = os.environ.get("COSMOS3_STAGE_DIR", "/tmp/cosmos3-stage")
NANO = ("nvidia/Cosmos3-Nano", "COSMOS3_NANO_REVISION")
GUARDRAILS = (("nvidia/Cosmos-1.0-Guardrail", "COSMOS_GUARDRAIL_REVISION"),
              ("nvidia/Cosmos-Guardrail1", "COSMOS_GUARDRAIL1_REVISION"),
              ("Qwen/Qwen3Guard-Gen-0.6B", "QWEN3_GUARD_REVISION"))
# What cosmos3_job.py requires before it serves (paths relative to the bundle root).
REQUIRED_MODEL = ("config.json", "model.safetensors.index.json",
                  "transformer/diffusion_pytorch_model.safetensors.index.json",
                  "vae/diffusion_pytorch_model.safetensors")
REQUIRED_GUARDRAIL = {"nvidia/Cosmos-1.0-Guardrail": ("config.json",),
                      "nvidia/Cosmos-Guardrail1": ("video_content_safety_filter/safety_filter.pt",),
                      "Qwen/Qwen3Guard-Gen-0.6B": ("config.json", "model.safetensors")}
S3_PREFIX = re.compile(r"^s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])(/[A-Za-z0-9._/-]*)?$")


def say(line):
    print(line, flush=True)


def stop(code, message):
    say("COSMOS3_STAGE_ERROR code=%d message=%s" % (code, json.dumps(message)))
    sys.exit(code)


def pins():
    values = {}
    with open(PINS, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    for _, key in (NANO,) + GUARDRAILS:
        if not re.match(r"^[0-9a-f]{40}$", values.get(key, "")):
            stop(2, "%s in %s must be a 40-hex commit, never a branch name" % (key, PINS))
    return values


def aws(args, capture=True):
    return subprocess.run(["aws"] + args, capture_output=capture, text=True)


def token():
    secret = os.environ.get("HF_TOKEN_SECRET_ID", "")
    if not secret:
        stop(2, "set HF_TOKEN_SECRET_ID to the Secrets Manager secret that holds a read-only Hugging Face token")
    out = aws(["secretsmanager", "get-secret-value", "--secret-id", secret, "--query", "SecretString", "--output", "text"])
    if out.returncode != 0:
        stop(3, "cannot read the secret %s (the build role may read exactly that secret)" % secret)
    value = out.stdout.strip()
    if value.startswith("{"):           # a JSON secret: the usual key names
        try:
            doc = json.loads(value)
            value = next((str(doc[k]) for k in ("token", "HF_TOKEN", "hf_token", "value") if doc.get(k)), "")
        except ValueError:
            value = ""
    if not re.match(r"^hf_[A-Za-z0-9]{20,}$", value):
        stop(3, "the secret %s holds no Hugging Face token (expected hf_...)" % secret)
    say("COSMOS3_STAGE token read from the secret (value not shown)")
    return value


def check_access(api, hf_token, repos):
    """Every pinned revision must be downloadable with the token; returns {repo: {path: size}} from Hugging Face.

    Metadata of a gated repository is public, so the check asks for download rights (auth_check) and names every
    licence that the token's account still has to accept, all at once."""
    from huggingface_hub.errors import GatedRepoError, RepositoryNotFoundError, RevisionNotFoundError

    sizes, refused = {}, []
    for repo, rev in repos:
        try:
            api.auth_check(repo, token=hf_token)
            info = api.model_info(repo, revision=rev, files_metadata=True, token=hf_token)
        except (GatedRepoError, RepositoryNotFoundError):
            refused.append(repo)
            continue
        except RevisionNotFoundError:
            stop(2, "%s has no revision %s: fix the pin in versions.env" % (repo, rev))
        sizes[repo] = {s.rfilename: s.size for s in (info.siblings or []) if s.size is not None}
        say("COSMOS3_STAGE access ok repo=%s revision=%s files=%d bytes=%d"
            % (repo, rev, len(sizes[repo]), sum(sizes[repo].values())))
    if refused:
        stop(3, "the token may not download %s. Sign in to Hugging Face with the token's account, open %s, accept each "
             "licence, then run the build again" % (", ".join(refused),
                                                     " and ".join("https://huggingface.co/" + r for r in refused)))
    return sizes


def download(hf_token, nano_rev, guardrails, bundle):
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import GatedRepoError, RepositoryNotFoundError, RevisionNotFoundError

    hub = os.path.join(bundle, "hf-cache", "hub")
    os.makedirs(hub, exist_ok=True)
    plan = [(NANO[0], nano_rev, {"local_dir": bundle})] + [(r, v, {"cache_dir": hub}) for r, v in guardrails]
    for repo, rev, where in plan:
        began = time.time()
        say("COSMOS3_STAGE download repo=%s revision=%s" % (repo, rev))
        for attempt in range(1, 6):
            try:
                snapshot_download(repo_id=repo, revision=rev, token=hf_token, max_workers=16, **where)
                break
            except (GatedRepoError, RepositoryNotFoundError, RevisionNotFoundError) as exc:
                stop(3, "%s refused the download (%s): accept its licence at https://huggingface.co/%s"
                     % (repo, type(exc).__name__, repo))
            except Exception as exc:  # noqa: BLE001 - throttling or a network error: retry, then stop
                if attempt == 5:
                    stop(4, "download of %s failed: %s" % (repo, type(exc).__name__))
                say("COSMOS3_STAGE retry repo=%s attempt=%d (%s)" % (repo, attempt, type(exc).__name__))
                time.sleep(30 * attempt)
        say("COSMOS3_STAGE downloaded repo=%s seconds=%d" % (repo, time.time() - began))


def snapshot_dir(hub, repo, rev):
    return os.path.join(hub, "models--" + repo.replace("/", "--"), "snapshots", rev)


def check(bundle, values, sizes):
    hub = os.path.join(bundle, "hf-cache", "hub")
    trees = [(NANO[0], bundle)] + [(r, snapshot_dir(hub, r, values[k])) for r, k in GUARDRAILS]
    for repo, root in trees:
        for name, size in sizes[repo].items():
            path = os.path.join(root, name)
            if not os.path.isfile(path) or os.path.getsize(path) != size:
                stop(5, "%s: %s is missing or has the wrong size (a throttled download can stop early)" % (repo, name))
    for name in REQUIRED_MODEL:
        if not os.path.isfile(os.path.join(bundle, name)):
            stop(5, "the model folder lacks %s" % name)
    for repo, key in GUARDRAILS:
        for name in REQUIRED_GUARDRAIL[repo]:
            if not os.path.isfile(os.path.join(snapshot_dir(hub, repo, values[key]), name)):
                stop(5, "%s lacks %s" % (repo, name))
    for top, dirs, files in os.walk(bundle):
        dirs[:] = [d for d in dirs if not (top == bundle and d in (".cache", "hf-cache"))]
        for name in files:
            if os.path.islink(os.path.join(top, name)):
                stop(5, "the model folder holds a symbolic link (%s): update huggingface_hub" % name)
    say("COSMOS3_STAGE checks ok (every file's size matches Hugging Face; the required files are present)")


def pack(bundle, tar_path):
    """One uncompressed tar with fixed order, owners and times: the same revisions give the same SHA-256."""
    env = dict(os.environ, LC_ALL="C")
    args = ["tar", "--sort=name", "--format=gnu", "--owner=0", "--group=0", "--numeric-owner", "--mtime=@0",
            "--mode=go-w", "--exclude=./.cache", "--exclude=./hf-cache/hub/.locks", "-C", bundle, "-cf", tar_path, "."]
    if subprocess.run(args, env=env).returncode != 0:
        stop(5, "tar failed (GNU tar is required)")
    digest = hashlib.sha256()
    with open(tar_path, "rb") as handle:
        for block in iter(lambda: handle.read(8 << 20), b""):
            digest.update(block)
    return digest.hexdigest(), os.path.getsize(tar_path)


def main():
    values = pins()
    dest = os.environ.get("COSMOS3_STAGE_S3_PREFIX", "").rstrip("/")
    if not S3_PREFIX.match(dest):
        stop(2, "set COSMOS3_STAGE_S3_PREFIX to s3://<datasets bucket>/<prefix>")
    hf_token = token()
    from huggingface_hub import HfApi

    nano_rev = values[NANO[1]]
    guardrails = [(repo, values[key]) for repo, key in GUARDRAILS]
    sizes = check_access(HfApi(), hf_token, [(NANO[0], nano_rev)] + guardrails)
    need = 2 * sum(sum(s.values()) for s in sizes.values()) + (10 << 30)
    os.makedirs(WORK, exist_ok=True)
    if shutil.disk_usage(WORK).free < need:
        stop(2, "%s has %d GiB free; staging needs about %d GiB" % (WORK, shutil.disk_usage(WORK).free >> 30, need >> 30))
    bundle = os.path.join(WORK, "bundle")
    shutil.rmtree(bundle, ignore_errors=True)
    download(hf_token, nano_rev, guardrails, bundle)
    check(bundle, values, sizes)
    tar_path = os.path.join(WORK, "bundle.tar")
    began = time.time()
    sha, size = pack(bundle, tar_path)
    say("COSMOS3_STAGE packed bytes=%d sha256=%s seconds=%d" % (size, sha, time.time() - began))
    shutil.rmtree(bundle, ignore_errors=True)
    name = "cosmos3-nano-%s-%s.tar" % (nano_rev[:12], sha[:12])
    uri = "%s/%s" % (dest, name)
    bucket, key = S3_PREFIX.match(uri).group(1), uri.split("/", 3)[3]
    head = aws(["s3api", "head-object", "--bucket", bucket, "--key", key, "--query", "Metadata.sha256", "--output", "text"])
    if head.returncode == 0 and head.stdout.strip() == sha:
        say("COSMOS3_STAGE already uploaded: %s" % uri)
    else:
        up = aws(["s3", "cp", tar_path, uri, "--only-show-errors", "--metadata",
                  "sha256=%s,nano-revision=%s" % (sha, nano_rev)], capture=False)
        if up.returncode != 0:
            stop(6, "upload to %s failed" % uri)
    manifest = {"schema": "pai.cosmos3-weights/v1", "archive": uri, "sha256": sha, "bytes": size,
                "repos": {r: v for r, v in [(NANO[0], nano_rev)] + guardrails},
                "files": {r: len(s) for r, s in sizes.items()}, "staged_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    manifest_path = tar_path + ".manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=1, sort_keys=True)
    if aws(["s3", "cp", manifest_path, uri + ".manifest.json", "--only-show-errors", "--content-type",
            "application/json"], capture=False).returncode != 0:
        stop(6, "upload of the manifest failed")
    os.remove(tar_path)
    say("COSMOS3_STAGED cosmos3_nano_archive=%s cosmos3_nano_sha256=%s bytes=%d" % (uri, sha, size))
    say("Set these two adoption values in edh-on-aws/infra (terraform.tfvars), then apply:")
    say('  catalog_adoption_values = { cosmos3_nano_archive = "%s", cosmos3_nano_sha256 = "%s" }' % (uri, sha))
    return 0


if __name__ == "__main__":
    sys.exit(main())
