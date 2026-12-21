# End-to-end example: teach a UR3 robot arm with GR00T, through EDH

This example shows how the pieces of the EDH integration work together on one real task. A Universal Robots UR3
arm picks up a small red block and places it on a white square target. The repository ships 27 recorded
demonstrations of that task. You turn them into a training dataset, fine-tune NVIDIA's GR00T N1.7 robot foundation
model on them through EDH's AWS Batch front door, and get the trained checkpoint and the run record back. The same
catalog also trains a Franka arm with reinforcement learning in Isaac Lab (step 7).

Everything an engineer does goes through `pai edh` and EDH: no AWS console, no shared workstation, and no
administrator once the one-time setup is done.

```mermaid
flowchart LR
  A["27 UR3 demonstrations<br/>training/data, Git LFS"] --> B["Convert to LeRobot v2<br/>on your desktop or laptop"]
  B --> C["Stage to the PAI<br/>datasets bucket"]
  C --> D["pai edh run gr00t-n17-finetune<br/>--embodiment ur3 --dataset ..."]
  D --> E["EDH submits to PAI's<br/>AWS Batch queue under your name"]
  E --> F["GPU job in PAI subnets:<br/>GR00T N1.7 fine-tune"]
  F --> G["Checkpoint, logs and run record<br/>in Amazon S3"]
  G --> H["pai edh runs show / logs / artifacts"]
```

## What you need

- The one-time setup of this component is done and `pai edh doctor` passes (see [adoption.md](adoption.md)).
- The GR00T component is deployed with AWS Batch (`isaac-gr00t-on-aws/infra`, `enable_batch = true`), its training
  image is built (`physical-ai/gr00t-training:n17`), and the catalog images are locked
  (`pai edh admin catalog images --build --write-lock`, then `terraform -chdir=edh-on-aws/infra apply`).
  `pai edh catalog` lists `gr00t-n17-finetune` as **ready** on Batch.
- A Hugging Face token in AWS Secrets Manager as `<project_name>/hf-token` (a plain string), because the job
  downloads the GR00T N1.7 base model unless your team staged the offline model archives.
- You are signed in: `pai edh login --user <your EDH user>`.
- On the computer where you prepare the data: Git LFS, Python 3.10 or later, and AWS credentials that can write to
  the PAI datasets bucket. An EDH desktop with the PAI software works well for this.

## 1. Get the demonstrations

The demonstrations are a 1.8 GB archive in Git LFS: 27 episodes of joint states, actions and a wrist camera, each
labelled with the task in plain language.

```bash
git lfs pull --include training/data/ur3_episodes_001_027.zip
unzip -o training/data/ur3_episodes_001_027.zip -d training/data/episodes
ls training/data/episodes/episodes | head -3
```

Both `training/data/episodes/` and the converted dataset below are ignored by Git.

## 2. Convert them to a LeRobot v2 dataset

GR00T reads the LeRobot v2 layout. The converter writes the parquet files, one MP4 video per episode and camera,
and `meta/modality.json`; it takes about 15 seconds.

```bash
python3 -m venv /tmp/gr00t-prep && /tmp/gr00t-prep/bin/pip install -q "zarr>=3" opencv-python-headless pandas pyarrow
/tmp/gr00t-prep/bin/python training/gr00t/convert_zarr_to_lerobot.py \
  --episodes-dir training/data/episodes/episodes --output-dir training/data/ur3_lerobot_dataset --camera wrist
```

## 3. Stage the dataset

The job role of the catalog entry reads datasets only from the PAI datasets bucket. The Foundation publishes its
name in AWS Systems Manager Parameter Store.

```bash
BUCKET=$(aws ssm get-parameter --name /<project_name>/datasets-bucket --query Parameter.Value --output text)
aws s3 sync training/data/ur3_lerobot_dataset/ "s3://$BUCKET/groot-data/ur3-lerobot/"
```

(`pai groot upload` still looks for the earlier CloudFormation Foundation stack; use `aws s3 sync` with the
Terraform Foundation.)

## 4. Preview the run

```bash
pai edh catalog
pai edh run gr00t-n17-finetune --embodiment ur3 --dataset "s3://$BUCKET/groot-data/ur3-lerobot/" --dry-run
```

The dry run resolves everything read-only and prints the exact request that EDH will receive: the job definition
and queue, the image pinned by digest, the settings (`EMBODIMENT_CONFIG=ur3`, `MAX_STEPS=15` for the smoke preset),
the dataset input, the time limits and the expected and maximum cost. `--embodiment ur3` matters: the image's
other embodiment (`g1_dex3`) expects 28 joints and would fail on this arm's data.

## 5. Fine-tune through EDH

```bash
pai edh run gr00t-n17-finetune --embodiment ur3 --dataset "s3://$BUCKET/groot-data/ur3-lerobot/" --watch
```

What happens: the CLI sends the request to EDH's API with your scoped token; EDH's controller submits it to PAI's
AWS Batch queue under PAI's submit policy and tags the job with your EDH user name; Batch starts a GPU instance in
the PAI subnets, pulls the image, and the run contract records status, logs and outputs in Amazon S3. `--watch`
follows it to the end; its exit code is the outcome.

The smoke preset (15 optimizer steps) proves the whole path. For a real policy use the full preset
(`--preset full`, 5000 steps, many hours on one GPU) or the four-GPU entry `gr00t-n17-finetune-4gpu`.

The job also appears in the EDH portal on the AWS Batch page, with you as its owner, and teammates who only have
an EDH account can start the same entry from there.

## 6. Get the results

```bash
pai edh runs list --entry gr00t-n17-finetune
pai edh runs show <run_id>
pai edh runs logs <run_id>
pai edh runs artifacts <run_id>
pai edh runs artifacts <run_id> --download ./gr00t-ur3
```

The run record names the owner, the image digest, the settings, the runtime and the cost estimate. The outputs
(the fine-tuned checkpoint and the training metadata) stay for the retention period that `pai edh runs show`
prints; `pai edh runs keep <run_id>` copies them to the models bucket.

## 7. The reinforcement-learning companion: a Franka arm in Isaac Lab

The same catalog trains arm policies with reinforcement learning. On your EDH desktop you can watch a few hundred
Franka arms learn to lift a cube in Isaac Lab, then train thousands of them on AWS Batch:

```bash
# On the desktop, interactively (Isaac Lab 3.0 task name):
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
  --rl_library rsl_rl --task Isaac-Lift-Franka --num_envs 256 --max_iterations 300

# At scale through EDH (the catalog image's task name), 4096 arms, 1500 iterations:
pai edh run isaac-lab-ppo --task Isaac-Lift-Cube-Franka-v0 --preset full --watch
pai edh runs artifacts <run_id>
```

## Validation status

See the validation table in the [README](../README.md#validation-status) for what ran on a live cluster.
