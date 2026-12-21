# End-to-end example: teach a UR3 robot arm with GR00T, through EDH

This example shows how the pieces of the EDH integration work together on one real task. A Universal Robots UR3
arm picks up a small block, red, green, yellow or another colour, and places it on a white square target. The
repository ships 27 recorded demonstrations of that task. You turn them into a training dataset, fine-tune NVIDIA's
GR00T N1.7 robot foundation model on them through EDH's AWS Batch front door, and get the trained checkpoint and the
run record back. Step 7 adds reinforcement learning in Isaac Lab: Franka arms on your EDH desktop and UR10 arms
through the same catalog.

The training goes through `pai edh` and EDH with your EDH sign-in: no AWS console, no shared workstation, and no
administrator once the setup below is done. You use your own AWS credentials only to stage the dataset and to read
the run records, logs and outputs.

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

## What you need

- The one-time setup of this component is done and `pai edh doctor --aws` passes (see [adoption.md](adoption.md)).
- A Hugging Face token in AWS Secrets Manager as `<project_name>/hf-token`, stored as a plain string (not a
  key/value pair). Create it first: the GR00T component's Terraform looks it up. The job uses it to download the
  GR00T N1.7 base model and its Cosmos-Reason2 backbone (offline model archives staged by your team would replace
  the download; that path has not been tested live yet). The account behind the token must have accepted the
  licence of the gated backbone at https://huggingface.co/nvidia/Cosmos-Reason2-2B (GR00T-N1.7-3B itself is not
  gated).
- The GR00T component deployed with AWS Batch (`isaac-gr00t-on-aws/infra`, `enable_batch = true`) and its N1.7
  training image in Amazon ECR as `<project_name>/gr00t-training`. The image build
  ([steps](../../isaac-gr00t-on-aws/batch-training-guide.md#step-3-rebuild-the-training-container)) pushes the
  dated tag `n17-<yyyymmdd>` that the image lock pins.
- For step 7: the Isaac Lab component deployed with AWS Batch (`isaac-lab-on-aws/infra`, `enable_batch = true`)
  and its image `<project_name>/isaac-lab:3.0.0-beta2-g1`
  ([build steps](../../isaac-lab-on-aws/batch-rl-training-guide.md#step-4-build-the-training-container)), and an EDH
  desktop with the PAI software (`pai edh desktop install <desktop>`).
- The catalog deployed with both images locked and the token mapped: run
  `pai edh admin catalog images gr00t-n17-finetune isaac-lab-ppo --project-name <project_name> --build --write-lock`,
  set `catalog_secrets = { "hf-token" = "<secret_arn>" }` in `edh-on-aws/infra` with the ARN of that secret, then run
  `terraform -chdir=edh-on-aws/infra apply`. `--project-name` is the `project_name` of your PAI deployment: the lock
  command does not read it from the team settings and otherwise assumes `physical-ai`, the name the test used.
  Without the mapping the job runs without the token and Hugging Face answers 401 Unauthorized. `pai edh catalog`
  then lists `gr00t-n17-finetune` and `isaac-lab-ppo` as **ready** on Batch.
- You are signed in: `pai edh login --user <user>`, with your EDH user name.
- On the computer where you prepare the data: Git LFS, Python 3.11 or later, because the converter needs zarr 3 (the
  test used Python 3.12), and AWS credentials that can read the Parameter Store parameter
  `/<project_name>/datasets-bucket` and write under `groot-data/` in that bucket. Reading the run records, logs and
  outputs in step 6 also uses your own AWS credentials.

## 1. Get the demonstrations

The demonstrations are a 1.8 GB archive in Git LFS: 27 episodes of joint states, actions and a wrist camera, each
labelled with the task in plain language.

```bash
git lfs pull --include training/data/ur3_episodes_001_027.zip     # not yet tested live in a fresh clone
unzip -o training/data/ur3_episodes_001_027.zip -d training/data/episodes
ls training/data/episodes/episodes | head -3
```

In the test the archive was already in the checkout. Both `training/data/episodes/` and the converted dataset
below are ignored by Git.

## 2. Convert them to a LeRobot v2 dataset

GR00T reads the LeRobot v2 layout. The converter writes one parquet file and one MP4 video per episode (27 of each
here) and `meta/modality.json`; in the test it took about 12 seconds.

```bash
python3 -m venv /tmp/gr00t-prep && /tmp/gr00t-prep/bin/pip install -q "zarr>=3" opencv-python-headless pandas pyarrow
/tmp/gr00t-prep/bin/python training/gr00t/convert_zarr_to_lerobot.py \
  --episodes-dir training/data/episodes/episodes --output-dir training/data/ur3_lerobot_dataset --camera wrist
```

## 3. Stage the dataset

The job role of the catalog entry may read datasets only under `groot-data/` in the PAI datasets bucket, unless the
PAI administrator changes that read scope. The Foundation publishes the bucket's name in AWS Systems Manager
Parameter Store.

```bash
DATASETS_BUCKET=$(aws ssm get-parameter --name /<project_name>/datasets-bucket --query Parameter.Value --output text)
aws s3 sync training/data/ur3_lerobot_dataset/ "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/"
```

In the test this uploaded 59 objects, about 32 MB. (`pai groot upload` did not find the bucket in the test, so use
`aws s3 sync`: it reads only the parameter `/physical-ai/datasets-bucket`, in the Region of `AWS_DEFAULT_REGION` or
else of `aws.region` in `config.json`, and then the earlier CloudFormation Foundation stack.)

## 4. Preview the run

```bash
pai edh catalog
pai edh run gr00t-n17-finetune --embodiment ur3 --dataset "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/" --dry-run
```

The dry run resolves everything read-only, submits nothing and prints the plan. In the test it printed the entry,
the backend (the job definition and queue), the image pinned by digest, the settings (`EMBODIMENT_CONFIG=ur3`,
`MAX_STEPS=15` for the smoke preset), the dataset input, the time limit, the expected and maximum cost, and where the
outputs go. `--embodiment ur3` matters: the entry's default, `g1_dex3`, is the configuration for the G1 Dex3 data
with 28 joints and does not match this arm's data (6 joints and a gripper).

## 5. Fine-tune through EDH

```bash
pai edh run gr00t-n17-finetune --embodiment ur3 --dataset "s3://$DATASETS_BUCKET/groot-data/ur3-lerobot/" --watch
```

What happens: the CLI sends the request to EDH's API with your scoped token; EDH's controller submits it to PAI's
AWS Batch queue under PAI's submit policy and tags the job with your EDH user name; Batch starts a GPU instance in
the PAI subnets and pulls the image; the job writes its outputs, and the run contract its record, status and log
parts, to Amazon S3, and AWS Batch sends the job's log lines to Amazon CloudWatch Logs. `--watch` follows the run to
the end and exits 0 when the run succeeds and non-zero when it fails. Without `--watch` the command prints the run
id, and `pai edh runs watch <run_id>` follows the run later; both ways were used in the test.

On the live test cluster the smoke preset took about 17 minutes end to end: about 1 minute waiting for a GPU
instance, 8.5 minutes pulling the image and 7 minutes running, including the model downloads from Hugging Face and
the 15 optimizer steps. The smoke preset proves the whole path. For a real policy use the full preset
(`--preset full`, 5000 steps, an estimated 12 hours on one GPU) or the four-GPU entry `gr00t-n17-finetune-4gpu`,
which is off by default and needs the GR00T component on a four-GPU instance type (list it in `catalog_enabled` of
`edh-on-aws/infra`, together with the other entries you deploy). Neither has been tested live yet.

The job also appears on the AWS Batch page of the EDH portal, with you as its owner. Starting the same entry from
the portal, for teammates who have only an EDH account, has not been tested live yet.

## 6. Get the results

```bash
pai edh runs list --entry gr00t-n17-finetune
pai edh runs show <run_id>
pai edh runs logs <run_id>
pai edh runs artifacts <run_id>
pai edh runs artifacts <run_id> --include '*.json' --download ./gr00t-ur3
```

`pai edh runs show` prints the owner, the settings, the runtime, the result (`embodiment ur3, 15 steps`), the
outputs with their expiry date and a cost estimate. The outputs, 35.5 GiB in the test, hold the final model, the
intermediate checkpoint `checkpoint-15/` (safetensors shards of about 12.6 GB and the optimizer state), the processor
and the training metadata, so download only what you need with `--include`. In its glob, `*` stays inside one
folder: `'*.json'` downloads only the JSON files at the top level, in the test `config.json`,
`model.safetensors.index.json`, `training_metadata.json` and `wandb_config.json`. To keep the outputs past their
expiry date, `pai edh runs keep <run_id> --all` copies all of them to the models bucket (without `--all` it copies
only the safetensors files at the top level and the training metadata); this has not been tested live yet.

## 7. The reinforcement-learning companion: Franka and UR10 arms in Isaac Lab

The same toolchain trains arm policies with reinforcement learning. On your EDH desktop you can watch Franka arms
learn to lift a cube in Isaac Lab, then train thousands of UR10 arms to reach targets on AWS Batch:

```bash
# On the desktop, interactively (Isaac Lab 3.0 task name), in the Newton viewer. Tested live with 64 arms and 300
# iterations; the warning "Could not find git repository" is harmless:
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
  --rl_library rsl_rl --task Isaac-Lift-Franka --num_envs 64 --max_iterations 300 --visualizer newton_gl

# At scale through EDH: 4096 UR10 arms reaching targets, 1000 iterations on one GPU (in the test it ran for 9 min
# 26 s once the image was pulled, cost about $0.85 and left the policy in model_999.pt). The catalog image runs
# Isaac Lab 3.0.0-beta2 (task names end in -v0); its Franka lift task Isaac-Lift-Cube-Franka-v0 failed in the test,
# because the image looks for the Franka model at a path that NVIDIA's asset server no longer serves, so use the
# UR10 there:
pai edh run isaac-lab-ppo --task Isaac-Reach-UR10-v0 --preset full --max-iterations 1000 --watch
pai edh runs artifacts <run_id>
```

`--visualizer newton_gl` opens the Newton OpenGL viewer, where you watch the arms while they train; without
`--visualizer` the same training runs without a viewer (tested with 5 iterations). Use the Newton viewer: the Kit
viewer (`--visualizer kit`) crashed in the test after about 26 seconds with CUDA error 719 on the G7 test desktop's
NVIDIA RTX PRO 4500 GPU. Playing a cloud-trained checkpoint back on the desktop has not been tested live yet.

## Validation status

Everything on this page ran live in December 2026, on a test account with an EDH 26.11.0 cluster, except what it
marks as not yet tested live: `git lfs pull` in a fresh clone, the offline model archives, the full preset of the
fine-tune, the four-GPU entry, starting the entry from the portal, `pai edh runs keep` and playing a cloud checkpoint
back on the desktop. Failed live: `pai groot upload` in step 3, and in step 7 the Franka task in the catalog image and
the Kit viewer on the G7 desktop. See the [README](../README.md#validation-status) for the whole component.
