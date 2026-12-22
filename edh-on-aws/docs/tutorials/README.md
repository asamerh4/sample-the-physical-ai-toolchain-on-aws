# Choose a tutorial for the job you want to run

Status (2026-12-21): [partly tested live](../../README.md#validation-status). Each row below gives its own status.

## What you get

One tutorial per ready-made job, from the first command to the result, with the output of the live test. In the
live test, each Isaac Lab and Arena job cost less than $2.50.

EDH (Engineering Development Hub) is the portal in your AWS account that runs these jobs. A catalog entry is a
ready-made job that you start with `pai edh run <entry>`; a pipeline chains several entries.

Times and prices come from the live test on 2026-12-21, and waits for a GPU vary. Prices are estimates from On-Demand
list prices, before discounts, storage and data transfer.

## Before you start

- You can sign in to EDH: see [Start here](../../README.md#start-here) in the README.
- Your EDH sign-in is enough to run and follow every job. AWS credentials on your computer add the `result` lines,
  the logs and the output files ([what needs which](../../README.md#what-works-with-only-your-edh-sign-in)).
- The desktop tutorial also needs an AWS identity that may install the PAI software.

## Pick a tutorial

| I want to | Tutorial | Catalog entry | Status | Time and cost |
|---|---|---|---|---|
| Check that a GPU job runs through EDH | [Run your first GPU job](first-gpu-job.md) | `gpu-check` | Tested live on AWS Batch and Amazon EKS | 1 min GPU wait, 7.5 to 8.5 min image pull; less than $1 |
| Check the GR00T compute | [Run your first GPU job](first-gpu-job.md#check-the-gr00t-compute) | `gpu-check-gr00t` | Tested live | Not recorded |
| Teach a G1 humanoid robot to walk | [Train a G1 humanoid robot to walk](train-g1-walking.md) | `isaac-lab-ppo` | Tested live | Smoke: 47 s training, about $0.79. Full: 33 min, about $2.41 |
| Score a walking policy in Isaac Lab Arena | [Score your G1 walking policy](score-g1-in-arena.md) | `arena-g1-velocity-eval` | Tested live | 2 min 49 s running, about $0.57, after the GPU wait |
| Check that Isaac Sim renders on a cloud GPU | [Score your G1 walking policy](score-g1-in-arena.md) | `arena-smoke` | Tested live | 15 min 31 s image pull, 8 min 40 s running; about $1.21 |
| Train, then score, in one command | [Score your G1 walking policy](score-g1-in-arena.md#train-and-score-in-one-command-not-tested-live) | pipeline `g1-velocity-train-eval` | Not tested live | Not measured; the plan shows the expected cost |
| Teach a UR10 robot arm to reach targets | [Train a UR10 robot arm](train-ur10-reach.md) | `isaac-lab-ppo` with `--task Isaac-Reach-UR10-v0` | Tested live | 9 min 26 s training, about $0.85 |
| Save a job as your team's own entry | [Train a UR10 robot arm](train-ur10-reach.md#save-it-as-your-teams-own-entry) | team entry `isaac-lab-ppo-ur10-reach` | Tested live (smoke preset) | 42 s training |
| Watch robot arms learn on my GPU desktop | [Train robot arms on your desktop](desktop-train-and-watch.md) | None: it runs on the desktop | Tested live | No job cost; the desktop's hourly price |
| Fine-tune GR00T N1.7 on UR3 arm demonstrations | [UR3 arm example](../example-ur3-arm.md) | `gr00t-n17-finetune` | Partly tested live (15-step smoke) | Smoke: about 17 min end to end |
| Fine-tune GR00T N1.7 on 4 GPUs | None yet | `gr00t-n17-finetune-4gpu` | Not tested live. Off by default: needs GR00T compute with 4 or more GPUs per instance | — |
| Fine-tune GR00T N1.6 | None yet | `gr00t-n16-finetune` | Not tested live. Off by default: needs the N1.6 image under a unique `n16-<commit>` tag | — |
| Score a GR00T policy for the G1 with Dex3 hands | None yet | `arena-g1-dex3-eval` | Not available yet. Off by default: its image needs a change to its evaluation script | — |
| Fine-tune GR00T on G1 Dex3 data, then score it | None yet | pipeline `gr00t-n17-g1-train-eval` | Not available yet: it needs `arena-g1-dex3-eval` | — |
| Generate robot videos with Cosmos 3 Nano | [Generate a robot video with Cosmos](generate-a-video-with-cosmos.md) | `cosmos3-nano-generate` | <!-- cosmos-status --> Tested live once on EKS. No AWS Batch backend. The overlay example `cosmos3-super-generate` is not tested live | 23 min GPU wait, 29 min running; about $3.47 |
| Start from an example team entry | [Team overlays](../../catalog/README.md#extends-and-team-overlays) | overlay example `isaac-lab-ppo-anymal` | Not tested live: an example, off by default | — |

## Do them in this order

1. [Run your first GPU job](first-gpu-job.md). It proves the whole path first.
2. [Train a G1 humanoid robot to walk](train-g1-walking.md).
3. [Score your G1 walking policy in Isaac Lab Arena](score-g1-in-arena.md).
4. [Train a UR10 robot arm to reach targets](train-ur10-reach.md), and save it as your team's own entry.
5. [Train robot arms on your GPU desktop and watch them learn](desktop-train-and-watch.md).

## Next

- [Train and evaluate on AWS with your EDH sign-in](../training-jobs.md)
- [Bring your own job into the catalog](../catalog-onboarding.md)
- [Fix a problem](../troubleshooting.md)
