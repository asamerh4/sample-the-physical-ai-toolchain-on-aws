# Example: teach a UR3 arm with GR00T

A Universal Robots UR3 arm picks up a small colored block and places it on a white square target. The repository
ships 27 recorded demonstrations of that task. This example turns them into a training dataset and fine-tunes NVIDIA
GR00T N1.7, a robot foundation model, on them through EDH. The last step adds reinforcement learning with Isaac Lab:
Franka arms on your desktop and UR10 arms on AWS Batch.

You prepare the data on your computer and upload it to the PAI Toolchain's datasets bucket. EDH submits the fine-tune
to the PAI Toolchain's AWS Batch queue, where it runs on a GPU in the PAI Toolchain's subnets. The checkpoint, the run
record and the logs land in Amazon S3 and Amazon CloudWatch Logs, and `pai edh runs` reads them back.

Prerequisites:

- the `pai` CLI, signed in to EDH, as in the [Quickstart](../README.md#quickstart)
- Git LFS and Python 3.11 or later on the computer where you prepare the data, because the converter needs zarr 3,
  which needs that Python
- AWS credentials there that can read the parameter `/<project_name>/datasets-bucket` and write under `groot-data/`
  in that bucket. Step 7 also uses them, to read the logs and outputs.

`<project_name>` is the `project_name` of your deployment, `physical-ai` by default. Run the commands of steps 1 to 7
from the root of your clone of this repository.

## 1. Add GR00T to your deployment

Steps 1 and 2 extend your deployment once, with AWS credentials, after the [one-time setup](one-time-setup.md). Skip
what your deployment already has, for example the GR00T component from
[step 8 of the one-time setup](one-time-setup.md#8-deploy-the-foundation-and-isaac-lab-on-the-pai-toolchains-network).

1. Store a read-only Hugging Face token in AWS Secrets Manager, as a plain string named `<project_name>/hf-token`.
   Create it before you deploy the GR00T component, because its Terraform looks the secret up:

   ```bash
   aws secretsmanager create-secret --name <project_name>/hf-token \
     --secret-string "<Hugging Face token>" --region <region>
   ```

   The token's Hugging Face account must have accepted the license of the gated backbone
   [nvidia/Cosmos-Reason2-2B](https://huggingface.co/nvidia/Cosmos-Reason2-2B). GR00T-N1.7-3B itself is not gated.
   [Step 5 of the GR00T Batch guide](../../isaac-gr00t-on-aws/batch-training-guide.md#step-5-store-the-huggingface-token)
   has the details.

2. Deploy the GR00T component with AWS Batch:

   ```bash
   terraform -chdir=isaac-gr00t-on-aws/infra init
   terraform -chdir=isaac-gr00t-on-aws/infra apply \
     -var="aws_region=<region>" -var="enable_batch=true"
   ```

3. Build the N1.7 training image. It lands in Amazon ECR as `<project_name>/gr00t-training`, with a dated tag
   `n17-<yyyymmdd>`. The build is described in
   [Step 3 of the GR00T Batch guide](../../isaac-gr00t-on-aws/batch-training-guide.md#step-3-rebuild-the-training-container).

## 2. Make the fine-tune available through EDH

This step pins the images that the jobs run and hands the Hugging Face token to the fine-tune.

1. Prepare the images of the fine-tune and of the Isaac Lab job, so that your jobs run these exact image versions:

   ```bash
   pai edh admin catalog images gr00t-n17-finetune isaac-lab-ppo \
     --project-name <project_name> --build --write-lock
   ```

   `--project-name` defaults to `physical-ai` and is not read from your settings.

2. Edit `edh-on-aws/infra/terraform.tfvars` and map the token to the ARN of its secret:

   ```hcl
   catalog_secrets = { "hf-token" = "<secret ARN>" }
   ```

   Without this mapping, the job runs without the token, and Hugging Face answers 401 Unauthorized.

3. Apply:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

4. Check the result:

   ```bash
   pai edh catalog
   ```

   `gr00t-n17-finetune` and `isaac-lab-ppo` should read `ready` under BATCH.

## 3. Get the demonstrations

The demonstrations are a 1.8 GB archive in Git LFS: 27 episodes of joint states, actions and a wrist camera. Each
episode is labeled with its task in plain language.

1. Download the archive, unless it is already in your checkout:

   ```bash
   git lfs pull --include training/data/ur3_episodes_001_027.zip
   ```

   `git lfs ls-files` marks the archive with `*` once it is downloaded, and with `-` while you have only a pointer.
   This download has not run live in a fresh clone.

2. Unpack it:

   ```bash
   unzip -o training/data/ur3_episodes_001_027.zip -d training/data/episodes
   ```

   The 27 episodes land in `training/data/episodes/episodes/`. Git ignores that folder and the converted dataset.

## 4. Convert them to a LeRobot v2 dataset

GR00T reads the LeRobot v2 layout. The converter writes one parquet file and one MP4 video per episode, and
`meta/modality.json`.

1. Create a Python environment for the converter:

   ```bash
   python3 -m venv /tmp/gr00t-prep
   /tmp/gr00t-prep/bin/pip install -q "zarr>=3" opencv-python-headless pandas pyarrow
   ```

2. Run the converter:

   ```bash
   /tmp/gr00t-prep/bin/python training/gr00t/convert_zarr_to_lerobot.py \
     --episodes-dir training/data/episodes/episodes \
     --output-dir training/data/ur3_lerobot_dataset \
     --camera wrist
   ```

   The conversion takes about 12 seconds. It writes 27 parquet files and 27 videos into
   `training/data/ur3_lerobot_dataset/`.

<!-- screenshot: example-ur3-arm-episode.png -->

*Screenshot to come: one frame of a converted episode, the UR3 wrist camera above a colored block and the target.*

## 5. Upload the dataset

The job may read datasets only under `groot-data/` in the PAI Toolchain's datasets bucket. The Foundation, the PAI
Toolchain's base layer, publishes the bucket's name in AWS Systems Manager Parameter Store. Run steps 5 and 6 in the
same shell, because step 6 uses `DATASETS_BUCKET`.

1. Read the bucket's name:

   ```bash
   DATASETS_BUCKET=$(aws ssm get-parameter --name /<project_name>/datasets-bucket \
     --query Parameter.Value --output text)
   ```

2. Upload the dataset:

   ```bash
   aws s3 sync training/data/ur3_lerobot_dataset/ \
     "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/"
   ```

   This uploads 59 objects, about 32 MB. Use `aws s3 sync` rather than `pai groot upload`, which looks for the
   earlier CloudFormation stack of the Foundation and does not find the bucket.

## 6. Fine-tune through EDH

The fine-tune needs `--embodiment ur3`. The default, `g1_dex3`, fits G1 humanoid data with 28 joints, not this arm's
6 joints and gripper.

1. Check the plan of the run:

   ```bash
   pai edh run gr00t-n17-finetune \
     --embodiment ur3 \
     --dataset "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/" \
     --dry-run
   ```

   The dry run submits nothing. It prints the job, where it runs, the image pinned by digest and the settings:
   `EMBODIMENT_CONFIG=ur3`, and `MAX_STEPS=15` for the smoke preset. It also prints the dataset, the time limit, the
   expected and maximum cost, and where the outputs go.

2. Submit the fine-tune and follow it to the end:

   ```bash
   pai edh run gr00t-n17-finetune \
     --embodiment ur3 \
     --dataset "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/" \
     --watch
   ```

   `pai` asks before it submits, follows the run to its end, and exits 0 when the run succeeds. If you stop
   watching, `pai edh runs watch <run id>` picks the run up again.

The smoke preset, 15 training steps, takes about 17 minutes end to end: about 1 minute of waiting for a GPU, 8.5
minutes of image pull and 7 minutes of running, including the model download from Hugging Face. The job also appears
on the AWS Batch page of the EDH portal, with you as its owner.

<!-- screenshot: 05-portal-batch-job-detail.png -->

*Screenshot to come: the EDH portal with the fine-tune job opened, status Succeeded, you as owner, and its logs.*

## 7. Get the results

Use the run id that step 6 printed.

1. Find your run and read its record:

   ```bash
   pai edh runs list --entry gr00t-n17-finetune
   pai edh runs show <run id>
   ```

   `runs show` prints the owner, the settings, the runtime, the result (`embodiment ur3, 15 steps`), the outputs
   with their expiry date and a cost estimate.

2. Read its log:

   ```bash
   pai edh runs logs <run id>
   ```

3. List the outputs, then download only what you need:

   ```bash
   pai edh runs artifacts <run id>
   pai edh runs artifacts <run id> --include '*.json' --download ./gr00t-ur3
   ```

   The outputs of the smoke run are about 35.5 GiB. They hold the final model, the checkpoint `checkpoint-15/` with
   safetensors shards of about 12.6 GB and the optimizer state, the processor and the training metadata. In the
   pattern of `--include`, `*` stays inside one folder, so `'*.json'` gets only the JSON files at the top level.

The outputs are deleted after 14 days, so download what you need before then.

## 8. Train arm policies with reinforcement learning

The same toolchain trains arm policies with reinforcement learning in Isaac Lab. You watch Franka arms learn on your
desktop, then train thousands of UR10 arms on AWS Batch.

The desktop part needs an EDH desktop with the PAI Toolchain's desktop software, as in [GPU desktops](gpu-desktop.md).
The AWS Batch part needs Isaac Lab with `enable_batch = true` and its image `<project_name>/isaac-lab:3.0.0-beta2-g1`,
which the one-time setup deploys
([build steps](../../isaac-lab-on-aws/batch-rl-training-guide.md#step-4-build-the-training-container)).

### Watch Franka arms learn on your desktop

In a terminal on your EDH desktop, train 64 Franka arms to lift a cube, in the Newton viewer. Without
`--visualizer`, Isaac Lab 3.0 opens no window.

```bash
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
  --rl_library rsl_rl \
  --task Isaac-Lift-Franka \
  --num_envs 64 \
  --max_iterations 300 \
  --visualizer newton_gl
```

The Newton viewer opens and shows the arms while they train, at about 26 frames per second on a G7 desktop. The
warning "Could not find git repository" is harmless. Task ids on the desktop have no `-v0` suffix, while the catalog
image keeps it.

<!-- screenshot: 02-desktop-newton-franka.png -->

*Screenshot to come: the Newton viewer on the GPU desktop, with a grid of Franka arms that learn to lift a cube.*

### Train UR10 arms at scale through EDH

On your own computer, run the built-in Isaac Lab job with the UR10 reach task. 4096 UR10 arms learn to reach targets
on one GPU.

```bash
pai edh run isaac-lab-ppo --task Isaac-Reach-UR10-v0 \
  --preset full --max-iterations 1000 \
  --watch
```

In the reference deployment, the run trained for 9 min 26 s after the image pull and cost about $0.85. It ended with
`iteration 999/1000, mean reward 0.38`, and `pai edh runs artifacts <run id>` lists the policy `model_999.pt`. To
offer this run to your team as a job of its own, see [Add your own EDH Catalog jobs](catalog-onboarding.md).

## Train longer or offline

None of the options in this section has run live yet.

The `full` preset trains 5000 steps, an estimated 12 hours on one GPU. Check its cost in the `--dry-run` plan first:

```bash
pai edh run gr00t-n17-finetune --preset full \
  --embodiment ur3 \
  --dataset "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/" \
  --watch
```

`gr00t-n17-finetune-4gpu` trains on one 4-GPU instance. It is off by default and needs the GR00T component on a
4-GPU instance type, as described in [Deploy an entry](training-jobs.md#deploy-an-entry).

With your own copies of the model archives in S3, the job downloads nothing from Hugging Face. Set all four values in
`catalog_adoption_values` of `edh-on-aws/infra`, or none of them: `gr00t_n17_base_model_archive`,
`gr00t_n17_base_model_sha256`, `cosmos_reason2_archive` and `cosmos_reason2_sha256`.

`pai edh runs keep <run id> --all` copies all outputs into the models bucket before they expire. Starting the job
from the EDH portal, and playing a cloud-trained policy back on the desktop, have not run live either.

## If something goes wrong

**The job fails with 401 from Hugging Face.** The token is not mapped, or its account has not accepted the model
license. Map the token with `catalog_secrets` and apply, as in step 2. Accept the license of
`nvidia/Cosmos-Reason2-2B` with the token's account.

**`gr00t-n17-finetune` reads `not deployed`.** Lock its image and apply, as in step 2.

**`pai groot upload` does not find the bucket.** Use `aws s3 sync`, as in step 5.

**`Isaac-Lift-Cube-Franka-v0` fails in the catalog image.** The image's Isaac Lab 3.0.0-beta2 looks for the Franka
model where NVIDIA no longer serves it. Train the UR10 task instead.

**The Kit viewer crashes with CUDA error 719.** Use `--visualizer newton_gl`.

More problems and their fixes are in [Training job problems](troubleshooting.md#training-job-problems).
