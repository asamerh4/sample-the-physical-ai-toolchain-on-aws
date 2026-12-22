# End-to-end example: teach a UR3 robot arm with GR00T, through EDH

Status (2026-12-21): partly tested live ([validation status](../README.md#validation-status)). The smoke fine-tune
ran live; the full fine-tune is not tested live.

## What you get

A GR00T N1.7 model fine-tuned on 27 recorded demonstrations of a UR3 robot arm, with its checkpoint and run record.
In the live test, the short fine-tune took about 17 minutes end to end.

## How the example works

A Universal Robots UR3 arm picks up a small colored block and places it on a white square target. The repository
ships 27 recorded demonstrations of that task.

You turn them into a training dataset. Then you fine-tune NVIDIA GR00T N1.7, a robot foundation model, on them
through EDH (Engineering Development Hub), the portal in your AWS account that runs your jobs. Step 7 adds
reinforcement learning with Isaac Lab: Franka arms on your desktop and UR10 arms on AWS Batch.

```mermaid
flowchart LR
  A["27 UR3 demonstrations<br/>training/data, Git LFS"] --> B["Convert to LeRobot v2<br/>with Python on your computer"]
  B --> C["Stage to the PAI<br/>datasets bucket"]
  C --> D["pai edh run gr00t-n17-finetune<br/>--embodiment ur3 --dataset ..."]
  D --> E["EDH submits your job to<br/>PAI's AWS Batch queue"]
  E --> F["GPU job in PAI subnets:<br/>GR00T N1.7 fine-tune"]
  F --> G["Checkpoint, run record and logs<br/>in Amazon S3 and<br/>Amazon CloudWatch Logs"]
  G --> H["pai edh runs show / logs / artifacts"]
```

## Before you start

- You can sign in: [README Start here](../README.md#start-here).
- Your setup has the GR00T parts in [Your setup must include](#your-setup-must-include).
- On the computer where you prepare the data, you have Git LFS and Python 3.11 or later. The converter needs zarr
  3, which needs that Python.
- There you also need your own AWS credentials that can read the parameter `/<project_name>/datasets-bucket` and
  write under `groot-data/` in that bucket. Step 6 uses them to read the logs and outputs.
- Run the commands of steps 1 to 6 from the root of your clone of this repository.

## Your setup must include

You add these once, with AWS credentials, after the [one-time setup](one-time-setup.md):

- The GR00T component with AWS Batch: `isaac-gr00t-on-aws/infra` with `enable_batch = true`.
- A read-only Hugging Face token in AWS Secrets Manager, named `<project_name>/hf-token` and stored as a plain
  string ([how](../../isaac-gr00t-on-aws/batch-training-guide.md#step-5-store-the-huggingface-token)). Create it
  before you apply the GR00T component, because its Terraform looks the secret up.
- The token's Hugging Face account has accepted the license of the gated backbone
  [nvidia/Cosmos-Reason2-2B](https://huggingface.co/nvidia/Cosmos-Reason2-2B). GR00T-N1.7-3B itself is not gated.
- The N1.7 training image in Amazon ECR as `<project_name>/gr00t-training`, with a dated tag `n17-<yyyymmdd>`
  ([build steps](../../isaac-gr00t-on-aws/batch-training-guide.md#step-3-rebuild-the-training-container)).
- For step 7 on AWS Batch: the Isaac Lab component with `enable_batch = true` and its image
  `<project_name>/isaac-lab:3.0.0-beta2-g1`
  ([build steps](../../isaac-lab-on-aws/batch-rl-training-guide.md#step-4-build-the-training-container)). For step 7
  on the desktop: an EDH desktop with the [PAI software](gpu-desktop.md#install-the-pai-software).

Then lock both images, so your jobs run these exact image versions:

```bash
pai edh admin catalog images gr00t-n17-finetune isaac-lab-ppo --project-name <project_name> --build --write-lock    # tested live
```

`--project-name` is the `project_name` of your PAI deployment. It defaults to `physical-ai` and is not read from
your settings. Next, map the token in `edh-on-aws/infra/terraform.tfvars`, with the ARN of its secret:

```hcl
catalog_secrets = { "hf-token" = "<secret_arn>" }
```

Then apply:

```bash
terraform -chdir=edh-on-aws/infra apply    # tested live
```

Without the mapping, the job runs without the token, and Hugging Face answers 401 Unauthorized. Check the result
with `pai edh catalog`: `gr00t-n17-finetune` and `isaac-lab-ppo` read `ready` under BATCH.

## 1. Get the demonstrations

The demonstrations are a 1.8 GB archive in Git LFS: 27 episodes of joint states, actions and a wrist camera. Each
episode is labeled with its task in plain language. The first command downloads the archive; skip it when the
archive is already in your checkout.

```bash
git lfs pull --include training/data/ur3_episodes_001_027.zip    # not tested live
unzip -o training/data/ur3_episodes_001_027.zip -d training/data/episodes    # tested live
```

`git lfs ls-files` marks the archive with `*` once it is downloaded; a `-` means only a pointer. The 27 episodes
land in `training/data/episodes/episodes/`. Git ignores that folder and the converted dataset.

## 2. Convert them to a LeRobot v2 dataset

GR00T reads the LeRobot v2 layout. The converter writes one parquet file and one MP4 video per episode, and
`meta/modality.json`.

```bash
# tested live
python3 -m venv /tmp/gr00t-prep && /tmp/gr00t-prep/bin/pip install -q "zarr>=3" opencv-python-headless pandas pyarrow
/tmp/gr00t-prep/bin/python training/gr00t/convert_zarr_to_lerobot.py \
  --episodes-dir training/data/episodes/episodes --output-dir training/data/ur3_lerobot_dataset --camera wrist
```

In the live test, the conversion took about 12 seconds. It wrote 27 parquet files and 27 videos into
`training/data/ur3_lerobot_dataset/`.

<!-- screenshot: example-ur3-arm-episode.png -->
> **Screenshot to come:** One frame of a converted episode: the UR3 wrist camera above a colored block and the target.

## 3. Stage the dataset

The job may read datasets only under `groot-data/` in the PAI datasets bucket. The Foundation, PAI's base layer,
publishes the bucket's name in AWS Systems Manager Parameter Store.

```bash
# tested live
DATASETS_BUCKET=$(aws ssm get-parameter --name /<project_name>/datasets-bucket --query Parameter.Value --output text)
aws s3 sync training/data/ur3_lerobot_dataset/ "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/"
```

In the live test, this uploaded 59 objects, about 32 MB. Use `aws s3 sync`: `pai groot upload` did not find the
bucket in the live test.

## 4. Preview the run

Run this in the same shell as step 3, which set `DATASETS_BUCKET`.

```bash
pai edh run gr00t-n17-finetune --embodiment ur3 --dataset "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/" --dry-run    # tested live
```

The dry run submits nothing. It prints the entry, where it runs, the image pinned by digest and the settings:
`EMBODIMENT_CONFIG=ur3`, and `MAX_STEPS=15` for the smoke preset. It also prints the dataset, the time limit, the
expected and maximum cost, and where the outputs go.

`--embodiment ur3` matters: the default, `g1_dex3`, fits G1 humanoid data with 28 joints, not this arm's 6 joints
and gripper.

## 5. Fine-tune through EDH

Submit the fine-tune and follow it to the end, in the same shell.

```bash
pai edh run gr00t-n17-finetune --embodiment ur3 --dataset "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/" --watch    # tested live
```

pai asks before it submits, then follows the run to its end, and exits 0 when the run succeeds. If you stop
watching, `pai edh runs watch <run id>` picks the run up again.

In the live test, the smoke preset (15 training steps) took about 17 minutes end to end. It waited about 1 minute
for a GPU, pulled the image in 8.5 minutes and ran for 7 minutes, including the model download from Hugging Face.

The job also appears on the AWS Batch page of the EDH portal, with you as its owner.

<!-- screenshot: 05-portal-batch-job-detail.png -->
> **Screenshot to come:** The EDH portal with the fine-tune job opened: status Succeeded, you as owner, and its logs.

## 6. Get the results

Find your run, then read its record, its log and its outputs. Use the run id that step 5 printed.

```bash
# tested live
pai edh runs list --entry gr00t-n17-finetune
pai edh runs show <run id>
pai edh runs logs <run id>
pai edh runs artifacts <run id>
pai edh runs artifacts <run id> --include '*.json' --download ./gr00t-ur3
```

`runs show` prints the owner, the settings, the runtime, the result (`embodiment ur3, 15 steps`), the outputs with
their expiry date and a cost estimate.

The outputs were 35.5 GiB in the live test. They hold the final model, the checkpoint `checkpoint-15/` with
safetensors shards of about 12.6 GB and the optimizer state, the processor and the training metadata. So download
only what you need with `--include`.

In the pattern of `--include`, `*` stays inside one folder: `'*.json'` gets only the JSON files at the top level.

> **Warning:** The outputs are deleted after 14 days. Download what you need before then.

## 7. Train arm policies with reinforcement learning

The same toolchain trains arm policies with reinforcement learning in Isaac Lab. Watch Franka arms learn on your
desktop, then train thousands of UR10 arms on AWS Batch.

### Watch Franka arms learn on your desktop

In a terminal on your EDH desktop, train 64 Franka arms to lift a cube, in the Newton viewer:

```bash
# tested live
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
  --rl_library rsl_rl --task Isaac-Lift-Franka --num_envs 64 --max_iterations 300 --visualizer newton_gl
```

The Newton viewer opens and shows the arms while they train. In the live test, it ran at about 26 frames per second
on a G7 desktop. The warning "Could not find git repository" is harmless.

Without `--visualizer`, Isaac Lab 3.0 opens no window. On the desktop, task ids have no `-v0` suffix; in the
catalog image they do.

<!-- screenshot: 02-desktop-newton-franka.png -->
> **Screenshot to come:** The Newton viewer on the GPU desktop, with a grid of Franka arms that learn to lift a cube.

### Train UR10 arms at scale through EDH

On your own computer, run the built-in Isaac Lab entry with the UR10 reach task:

```bash
pai edh run isaac-lab-ppo --task Isaac-Reach-UR10-v0 --preset full --max-iterations 1000 --watch    # tested live
```

4096 UR10 arms learn to reach targets on one GPU. In the live test, the run took 9 min 26 s after the image pull and
cost about $0.85.

Its result was `iteration 999/1000, mean reward 0.38`. `pai edh runs artifacts <run id>` lists the policy
`model_999.pt`.

## Train longer or offline (not tested live)

```bash
pai edh run gr00t-n17-finetune --preset full --embodiment ur3 --dataset "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/" --watch    # not tested live
```

- `--preset full` trains 5000 steps, an estimated 12 hours on one GPU. Check its cost in the `--dry-run` plan
  first.
- `gr00t-n17-finetune-4gpu` trains on one 4-GPU instance. It is off by default and needs the GR00T component on a
  4-GPU instance type ([Deploy an entry](training-jobs.md#deploy-an-entry)).
- With your own copies of the model archives in S3, the job downloads nothing from Hugging Face. Set all four
  adoption values or none: `gr00t_n17_base_model_archive`, `gr00t_n17_base_model_sha256`,
  `cosmos_reason2_archive` and `cosmos_reason2_sha256`.
- `pai edh runs keep <run id> --all` copies all outputs into the models bucket before they expire.
- Starting the entry from the EDH portal, and playing a cloud-trained policy back on the desktop, are not tested
  live either.

## If something goes wrong

| You see | Do this |
|---|---|
| The job fails with 401 from Hugging Face | Map the token with `catalog_secrets` and apply. Accept the license of `nvidia/Cosmos-Reason2-2B` with the token's account |
| `gr00t-n17-finetune` reads `not deployed` | Lock its image and apply, as in [Your setup must include](#your-setup-must-include) |
| `pai groot upload` does not find the bucket | Use `aws s3 sync`, as in step 3 |
| `Isaac-Lift-Cube-Franka-v0` fails in the catalog image | Its Isaac Lab 3.0.0-beta2 looks for the Franka model where NVIDIA no longer serves it. Train the UR10 task instead |
| The Kit viewer crashes with CUDA error 719 | Use `--visualizer newton_gl` |

For more problems and fixes, see [Fix a problem](troubleshooting.md#training-job-problems).

## Validation status

Everything on this page ran live on 2026-12-21, on a test deployment with EDH 26.11.0, except what it marks as not
tested live:

- Not tested live: `git lfs pull` in a fresh clone, the full fine-tune, the 4-GPU entry and the offline model
  archives.
- Also not tested live: a start from the portal, `pai edh runs keep` and playing a cloud-trained policy back on the
  desktop.
- Failed live: `pai groot upload` in step 3, the Franka lift task in the catalog image, and the Kit viewer on the
  desktop.

The status of the whole component is in the [README](../README.md#validation-status).

## Next

- [Step-by-step tutorials for every catalog entry](tutorials/README.md)
- [Bring your own job into the catalog](catalog-onboarding.md)
- [Follow a run and get its results](training-jobs.md#follow-a-run-and-get-its-results)
