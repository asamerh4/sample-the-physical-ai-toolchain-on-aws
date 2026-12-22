# Generate a video with Cosmos 3 Nano through EDH

<!-- cosmos-status -->
Status (2026-12-22): [tested live](../../../README.md#validation-status) once on Amazon EKS, with every one-time step
below.

**What you get:** one new robot video from a reference clip and a text prompt, made by NVIDIA Cosmos 3 Nano on one
L40S-class GPU in your Amazon EKS cluster. You start it with your EDH sign-in. In the live test a run took 29 minutes
once it had a GPU, for about $3.47: 17 minutes to restore the weights, under a minute to start the server, 11 minutes
to generate. A step-by-step walk-through is the tutorial
[Generate a robot video with Cosmos](../../../docs/tutorials/generate-a-video-with-cosmos.md).

The catalog entry is `cosmos3-nano-generate`. It runs PAI's validated Cosmos 3 Nano pipeline
([cosmos-on-aws](../../../../cosmos-on-aws/README.md)) as a catalog job: offline weights, a run record, and the
EDH portal's job list.

## Before you start

- Your EKS cluster is connected to EDH ([run-on-eks.md](../../../docs/run-on-eks.md)). Its GPU pool has g6e (L40S,
  48 GB) or larger nodes.
- The Cosmos image build of `cosmos-on-aws/infra` is on (`enable_image_builds = true`).
- A read-only Hugging Face token is in AWS Secrets Manager and mapped in `edh-on-aws/infra` as
  `catalog_secrets = { hf-token = "<secret ARN>" }`.
- The token's Hugging Face account accepted two licences, once:
  [nvidia/Cosmos-1.0-Guardrail](https://huggingface.co/nvidia/Cosmos-1.0-Guardrail) and
  [nvidia/Cosmos-Guardrail1](https://huggingface.co/nvidia/Cosmos-Guardrail1). Cosmos 3 Nano itself is not gated.
- You have AWS admin credentials for the one-time steps 1 to 4. Step 5 needs only your EDH sign-in.

## One-time setup

### 1. Build the job image

Run this on your computer. The build runs in the Cosmos image build project in AWS; nothing is built locally.

```bash
edh-on-aws/catalog/images/cosmos3-job/build.sh --codebuild <project>-<environment>-cosmos3-build
```

Expected last lines (6.5 minutes in the live test; a first build also copies the 30 GB base image into your ECR):

```text
COSMOS3_IMAGE pushed <registry>/<project>/cosmos3:cosmos3-job-<12 hex> sha256:<digest>
build <build id>: SUCCEEDED
```

### 2. Lock the image

```bash
pai edh admin catalog images cosmos3-nano-generate --region <region> --build --write-lock
```

This adds the run recorder to the image inside ECR (nothing is pulled) and writes the git-ignored image lock.

### 3. Stage the weights, once

The jobs never download from Hugging Face. They restore one checked archive from S3. Make it with the weights
build: add `cosmos3_weights_build = true` to your `edh-on-aws/infra` settings and apply, then start the build.

```bash
terraform -chdir=edh-on-aws/infra apply
aws codebuild start-build --region <region> --project-name <project>-<environment>-cosmos3-weights
```

When it ends, its log (CloudWatch, `/aws/codebuild/<project>-<environment>-cosmos3-weights`) shows the two values:

```text
COSMOS3_STAGED cosmos3_nano_archive=s3://<datasets bucket>/cosmos3-assets/archives/cosmos3-nano-<rev>-<sha>.tar cosmos3_nano_sha256=<64 hex> bytes=<size>
```

If a licence is missing, the build stops within seconds and names the page where you accept it. In the live test the
build took 8 minutes 20 seconds and staged a 53.8 GB archive.

### 4. Turn the entry on

Add the entry and three values to your `edh-on-aws/infra` settings. Keep the entries you already use in the list.

```hcl
catalog_enabled = ["gpu-check", "isaac-lab-ppo", "cosmos3-nano-generate"]   # plus your other entries
catalog_adoption_values = {
  cosmos3_nano_archive      = "s3://<datasets bucket>/cosmos3-assets/archives/<file>.tar"
  cosmos3_nano_sha256       = "<64 hex>"
  cosmos_default_input_clip = "s3://<datasets bucket>/groot-data/<dataset>/videos/chunk-000/<camera>/episode_000000.mp4"
}
```

Then apply both roots, in this order:

```bash
terraform -chdir=edh-on-aws/infra apply
terraform -chdir=edh-on-aws/eks apply -var-file=<your eks settings> \
  -var "catalog_profiles_json=$(terraform -chdir=edh-on-aws/infra output -raw catalog_eks_profiles)"
```

## Generate a clip

```bash
pai edh run cosmos3-nano-generate --prompt "The robot arm picks up the red cube and places it in the bin" --watch
```

Use `--input-clip s3://<datasets bucket>/groot-data/...` for another reference clip, `--seed` for a variation and
`--steps` (10 to 50, default 35) for speed against detail. Then:

```bash
pai edh runs show <run id>
pai edh runs artifacts <run id> --download
```

The run's outputs are `generated.mp4`, `reference.mp4` (the H.264 copy the model got) and `result.json`.

## If something goes wrong

The job ends with one `COSMOS3_RESULT` line, and `pai edh runs show` prints its summary. The exit code names the
step that failed.

| Exit | Reason | What to do |
|---|---|---|
| 20 | `config` | Fix the named setting (for example an empty `--prompt`). |
| 21 | `input` | The clip must be a video in the entry's datasets scope (`groot-data/` by default). |
| 22, 23 | `weights-config`, `weights-download` | Check both adoption values; the job reads only the datasets bucket. |
| 24, 25 | `weights-checksum`, `weights-layout` | Stage the weights again (step 3) and copy both new values. |
| 26 | `scratch` | The node's disk is too small for the 54 GiB restore. |
| 27 | `gpu` | The node needs a GPU with 44 GiB or more, and a driver for CUDA 13. |
| 28, 29 | `server-start`, `server-ready` | Read the `[vllm]` lines of the log. |
| 31, 32 | `generation-failed`, `generation-timeout` | Read the `[vllm]` lines; try again, or a longer `--max-runtime`. |

More: [docs/troubleshooting.md](../../../docs/troubleshooting.md).

## How the image works (reference)

- **Base:** vLLM-Omni's Cosmos 3 image, pinned by digest in [versions.env](versions.env). It already has Python
  3.12 with boto3, vLLM-Omni, the Cosmos guardrails and ffmpeg. This image adds only
  [cosmos3_job.py](cosmos3_job.py) and the pins. The build stops unless its self-check passes.
- **One run:** check the GPU and CUDA; copy the clip and convert it to H.264; stream the weights archive from S3
  through SHA-256 into `/scratch` (nothing is used before the checksum matches); start vLLM-Omni on 127.0.0.1;
  send the request as plain form fields; poll; upload the outputs.
- **Network:** the server listens only inside the job. The EKS front door admits no inbound traffic to the pod.
- **Weights bundle:** Cosmos 3 Nano as plain files at the archive root, and the three pinned guardrail models in
  Hugging Face cache layout under `hf-cache/hub/`. [stage_weights.py](stage_weights.py) packs it reproducibly: the
  same revisions give the same SHA-256.
- **Weights build permissions:** the build's role reads exactly the `hf-token` secret and writes only objects under
  `cosmos3-assets/archives/` (no delete). Only AWS administrators can start it.
- **Tests:** `tests/edh/test_cosmos3_job.py` runs the entrypoint against a fake server, fake tools and an
  in-memory S3; `edh-on-aws/infra/tests/catalog.tftest.hcl` checks the weights build's permissions.

## Next

- [Run jobs on your EKS cluster](../../../docs/run-on-eks.md)
- [All catalog entries](../../README.md)
