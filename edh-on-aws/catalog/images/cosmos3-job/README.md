# The Cosmos 3 Nano job image

This folder builds the image of the [EDH Catalog job](../../README.md) `cosmos3-nano-generate`. The job makes one
new robot video from a reference clip and a text prompt with NVIDIA Cosmos 3 Nano, on one L40S-class GPU in your
Amazon EKS cluster. Engineers start it with their EDH sign-in. The tutorial
[Generate a robot video with Cosmos](../../../docs/tutorials/generate-a-video-with-cosmos.md) walks through a run.

The job runs the PAI Toolchain's Cosmos 3 Nano pipeline from [cosmos-on-aws](../../../../cosmos-on-aws/README.md) as
an EDH Catalog job, with offline weights, a run record, and a place in the EDH portal's job list.

<!-- cosmos-status -->
The job runs on Amazon EKS. Its local runs are not tested live.

## How the job works

The image builds on vLLM-Omni's Cosmos 3 image, pinned by digest in [versions.env](versions.env). That base already
has Python 3.12 with boto3, vLLM-Omni, the Cosmos guardrails and ffmpeg, so this image adds only
[cosmos3_job.py](cosmos3_job.py) and the pins. The build stops unless its self-check passes.

A run checks the GPU and CUDA, copies the clip and converts it to H.264, then streams the weights archive from S3
through SHA-256 into `/scratch`. Nothing is used before the checksum matches. The run then starts vLLM-Omni on
127.0.0.1, sends the request as plain form fields, polls, and uploads the outputs. The server listens only inside the
job, and the EKS front door admits no inbound traffic to the pod.

The jobs never download from Hugging Face. They restore one checked archive from S3, the weights bundle. It holds
Cosmos 3 Nano as plain files at the archive root, and the three pinned guardrail models in Hugging Face cache layout
under `hf-cache/hub/`. [stage_weights.py](stage_weights.py) packs it reproducibly, so the same revisions give the
same SHA-256.

A separate weights build makes the bundle. Its role reads exactly the `hf-token` secret and writes only objects under
`cosmos3-assets/archives/`, without delete. Only AWS administrators can start it.

`tests/edh/test_cosmos3_job.py` runs the entrypoint against a fake server, fake tools and an in-memory S3.
`edh-on-aws/infra/tests/catalog.tftest.hcl` checks the weights build's permissions.

## Set up the job once

Steps 1 to 4 need AWS admin credentials. `<project>` and `<environment>` are your `project_name` and `environment`,
by default `physical-ai` and `dev`. You also need:

- an EKS cluster connected to EDH, as in [jobs on EKS](../../../docs/run-on-eks.md), whose GPU pool has g6e (L40S,
  48 GB) or larger nodes;
- the Cosmos image build of `cosmos-on-aws/infra` turned on (`enable_image_builds = true`);
- a read-only Hugging Face token in AWS Secrets Manager, mapped in `edh-on-aws/infra` as
  `catalog_secrets = { hf-token = "<secret ARN>" }`;
- a Hugging Face account for that token that has accepted two licences, once:
  [nvidia/Cosmos-1.0-Guardrail](https://huggingface.co/nvidia/Cosmos-1.0-Guardrail) and
  [nvidia/Cosmos-Guardrail1](https://huggingface.co/nvidia/Cosmos-Guardrail1). Cosmos 3 Nano itself is not gated.

### 1. Build the job image

The build runs in the Cosmos image build project in AWS, so nothing is built on your computer. It took 6.5 minutes in
the reference deployment. A first build also copies the 30 GB base image into your ECR.

```bash
edh-on-aws/catalog/images/cosmos3-job/build.sh \
  --codebuild <project>-<environment>-cosmos3-build
```

The build ends with:

```text
COSMOS3_IMAGE pushed <registry>/<project>/cosmos3:cosmos3-job-<12 hex> sha256:<digest>
build <build id>: SUCCEEDED
```

### 2. Add the run recorder to the image

This adds the run recorder to the image inside ECR, without pulling it, and writes the image lock, which Git ignores:

```bash
pai edh admin catalog images cosmos3-nano-generate --region <region> \
  --build --write-lock
```

### 3. Stage the model weights in S3

The weights build packs the weights into one checked archive in S3, which every run restores. It took 8 minutes
20 seconds in the reference deployment and staged a 53.8 GB archive.

1. Turn on the weights build. Edit `edh-on-aws/infra/terraform.tfvars` and add:

   ```hcl
   cosmos3_weights_build = true
   ```

2. Apply:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

3. Start the weights build:

   ```bash
   aws codebuild start-build --region <region> \
     --project-name <project>-<environment>-cosmos3-weights
   ```

   If a licence is missing, the build stops within seconds and names the page where you accept it.

4. When the build ends, its log in CloudWatch, `/aws/codebuild/<project>-<environment>-cosmos3-weights`, shows the
   two values for step 4:

   ```text
   COSMOS3_STAGED cosmos3_nano_archive=s3://<datasets bucket>/cosmos3-assets/archives/cosmos3-nano-<rev>-<sha>.tar cosmos3_nano_sha256=<64 hex> bytes=<size>
   ```

### 4. Turn on the job

1. Edit `edh-on-aws/infra/terraform.tfvars`. Add the job to `catalog_enabled`, keeping the jobs you already use in
   the list, and set the two values from step 3 and a default reference clip:

   ```hcl
   catalog_enabled = ["gpu-check", "isaac-lab-ppo", "cosmos3-nano-generate"]
   catalog_adoption_values = {
     cosmos3_nano_archive      = "s3://<datasets bucket>/cosmos3-assets/archives/<file>.tar"
     cosmos3_nano_sha256       = "<64 hex>"
     cosmos_default_input_clip = "s3://<datasets bucket>/groot-data/<dataset>/videos/chunk-000/<camera>/episode_000000.mp4"
   }
   ```

2. Apply `edh-on-aws/infra` first:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

3. Then apply `edh-on-aws/eks`, which takes the job profiles from the output of `edh-on-aws/infra`:

   ```bash
   terraform -chdir=edh-on-aws/eks apply -var-file=<your eks settings> \
     -var "catalog_profiles_json=$(terraform -chdir=edh-on-aws/infra output -raw catalog_eks_profiles)"
   ```

## Generate a clip

This needs only your EDH sign-in. In the reference deployment a run took 29 minutes once it had a GPU, for about
$3.47: 17 minutes to restore the weights, under a minute to start the server and 11 minutes to generate.

1. Start a run and follow it:

   ```bash
   pai edh run cosmos3-nano-generate --watch \
     --prompt "The robot arm picks up the red cube and places it in the bin"
   ```

   Use `--input-clip s3://<datasets bucket>/groot-data/...` for another reference clip, `--seed` for a variation, and
   `--steps` (10 to 50, default 35) to trade speed against detail.

2. Show the result:

   ```bash
   pai edh runs show <run id>
   ```

3. Download the outputs:

   ```bash
   pai edh runs artifacts <run id> --download
   ```

The outputs are `generated.mp4`, `reference.mp4` (the H.264 copy the model got) and `result.json`.

## If something goes wrong

The job ends with one `COSMOS3_RESULT` line, and `pai edh runs show` prints its summary. The exit code names the step
that failed:

| Exit | Reason | What to do |
|---|---|---|
| 20 | `config` | Fix the named setting, for example an empty `--prompt`. |
| 21 | `input` | The clip must be a video in the job's datasets scope (`groot-data/` by default). |
| 22, 23 | `weights-config`, `weights-download` | Check both adoption values. The job reads only the datasets bucket. |
| 24, 25 | `weights-checksum`, `weights-layout` | Stage the weights again (step 3) and copy both new values. |
| 26 | `scratch` | The node's disk is too small for the 54 GiB restore. |
| 27 | `gpu` | The node needs a GPU with 44 GiB or more, and a driver for CUDA 13. |
| 28, 29 | `server-start`, `server-ready` | Read the `[vllm]` lines of the log. |
| 31, 32 | `generation-failed`, `generation-timeout` | Read the `[vllm]` lines. Try again, or set a longer `--max-runtime`. |

More causes and fixes are in [troubleshooting](../../../docs/troubleshooting.md).
