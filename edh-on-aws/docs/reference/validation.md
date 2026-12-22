# Live-test record (reference)

Status (2026-12-21): partly tested live ([validation status](../../README.md#validation-status)).

## What you get

The evidence behind the validation status: what ran live, how long it took, what it cost, what failed and what has
not run yet. The checklist at the end tests your own deployment; its first job took about 10 minutes and cost under
$1 in the live test.

## How to read the status

EDH (Engineering Development Hub) is the open-source portal in your AWS account that gives you GPU desktops and runs
your jobs. PAI (the Physical AI Toolchain) is this repository. Every step in these docs carries one of three labels:

| Label | Meaning |
|---|---|
| Tested live | Ran on real AWS infrastructure with an EDH 26.11.0 cluster, and passed |
| Not tested live | No live run is recorded; offline tests may still cover it |
| Failed live | Ran live and failed; [Failed live, and why](#failed-live-and-why) gives the reason |

A page is partly tested live when only some of its steps are. All live runs used one test setup, from 2026-12-17 to
2026-12-21:

- one AWS account and Region with an EDH 26.11.0 cluster, and PAI inside EDH's network (the default);
- AWS Batch on g6e.4xlarge instances, each with one NVIDIA L40S GPU;
- one G7 desktop (g7.8xlarge, NVIDIA RTX PRO 4500 with 32 GB) on EDH's Ubuntu 24.04 stack;
- for the EKS test, one Amazon EKS cluster on Kubernetes 1.37.

Your account and cluster differ, so run the [checklist](#check-a-new-deployment-yourself) on your own deployment.
Prices are On-Demand list prices before discounts, storage and data transfer: treat them as estimates. Times include
the wait for GPU capacity, which varies; g6e capacity was scarce during the tests.

## The setup

The one-time setup connects PAI to your EDH cluster once, with admin rights. It ran from 2026-12-18 to 2026-12-21.
Its setup runbook is the set of files that `edh-on-aws/infra` writes into `edh-on-aws/infra/build/`. The guardrail
is a deny-only policy that stops EDH's account-wide roles from changing PAI's tagged resources.

| What ran | Result |
|---|---|
| `edh-on-aws/infra`, applied several times | Tested live: PAI's subnets, the desktop software, the training resources and the setup runbook files |
| `edh-on-aws/operator`, the EDH-side AWS changes | Tested live: PAI's address range on EDH's network, the guardrail on eight EDH roles, the Batch submit policy, the desktop-role policies |
| `foundation/infra`, PAI's base layer of buckets, image repositories and roles, with `network_mode = "existing"` | Tested live, on PAI's subnets in EDH's network |
| `isaac-lab-on-aws/infra` and `isaac-gr00t-on-aws/infra` with `enable_batch = true` | Tested live, deployed together; images built with AWS CodeBuild |
| `pai edh admin catalog images <entry_ids> --build --write-lock`, then `edh-on-aws/infra` again | Tested live for the Isaac Lab, GR00T N1.7 and Arena images and their job definitions |
| The Hugging Face token for GR00T, mapped with `catalog_secrets` | Tested live |
| The runbook steps in the EDH portal and in the account | Not tested live |
| `pai edh admin bundle verify --aws`, `pai edh admin bundle render` and a first `pai edh init` | Not tested live; the apply wrote the runbook files itself |

## Sign-in and checks

| What ran | Result |
|---|---|
| `pai edh login` with a password and a certificate pin, the fingerprint of the portal's certificate | Tested live; later sign-ins need no flags |
| `pai edh login --token-stdin`, with a token on standard input | Tested live, in the newcomer test. Creating the token on the portal page My API Tokens is not tested live |
| `pai edh whoami`, `catalog`, `run <entry> --dry-run`, `run <entry>`, `runs list`, `runs show`, `eks clusters`, `desktop list`, `batch queues` | Tested live with an EDH sign-in only, without AWS credentials |
| `pai edh doctor --aws` | Tested live: 29 checks passed |
| `pai edh login` on the desktop | Tested live: the settings come from `/etc/pai/config.json` |
| `pai edh admin user add`, `remove` and `reset-password` | Not tested live |

### The newcomer test

The [newcomer test](../../tests/newcomer/README.md) runs the start path on a throwaway Ubuntu 24.04 EC2 instance with
no inbound access. It works as an ordinary user, with AWS credentials switched off. Its last recorded run passed
every step:

- `pip install -e .` took 31 s, and `pai edh doctor` passed in 3 s.
- The token sign-in, `whoami`, the desktop project setting, `tree`, `catalog`, the `gpu-check` dry run and a team
  catalog entry took 0 to 2 s each.
- The whole run took about 5 minutes, including creating and removing the instance.

Its `--live` option also submits `gpu-check` for real. That option has no recorded run (not tested live).

## Desktops and their software

| What ran | Result |
|---|---|
| A G7 desktop created in the EDH portal, on EDH's Ubuntu 24.04 stack | Tested live; EDH installed the GPU driver |
| `pai edh desktop install <desktop>`, from your computer | Tested live: all five stages (base, Isaac Sim, Isaac Lab, containers, pai CLI) and the verify step; Isaac Sim took about 6 minutes |
| The same install again, with nothing to change | Tested live: under 2 minutes |
| `pai edh desktop install <desktop> --dry-run` | Tested live: prints the plan and changes nothing |
| `pai edh desktop install <desktop> --smoke --accept-eula`, the short self-test | Tested live: Isaac Sim starts headless, and Isaac Lab trains `Isaac-Cartpole-Direct` |
| Isaac Lab on the desktop: `Isaac-Lift-Franka`, 64 environments | Tested live: 5 iterations without a viewer, and 300 in the Newton viewer at about 26 frames per second |
| The install gives you, the desktop owner, the Isaac Sim and Isaac Lab folders | Tested live. This is intended: you have full control of your desktop |

## Training through EDH on AWS Batch

These runs went through EDH to PAI's AWS Batch queues on 2026-12-21. A catalog entry is one ready-made job, and its
preset is its size: smoke is a short test, full a real run. Where it was measured, the image pull took 7.5 to 8.5
minutes, and 15 min 31 s for the larger image of `arena-smoke`. "Ran" is the time after the image pull.

| Entry and settings | Result | Time and cost (estimates) |
|---|---|---|
| `gpu-check` | "GPU NVIDIA L40S, CUDA 12.8" | About 1 min capacity wait, seconds of running; about $0.43 |
| `gpu-check-gr00t` | Passed on the GR00T compute (NVIDIA L40S) | Not recorded |
| `isaac-lab-ppo`, smoke preset: G1 humanoid walking, 256 environments, 10 iterations | "iteration 9/10, mean reward -6.07"; `model_0.pt` and `model_9.pt` uploaded | Ran 47 s; about $0.79 |
| `isaac-lab-ppo --preset full`: 4096 environments, 1500 iterations | "iteration 1499/1500, mean reward 22.86"; `model_1499.pt` | Ran 33 min 08 s; about $2.41 |
| `isaac-lab-ppo --task Isaac-Reach-UR10-v0 --preset full --max-iterations 1000` | "iteration 999/1000, mean reward 0.38"; `model_999.pt` | Ran 9 min 26 s; about $0.85 |
| `gr00t-n17-finetune --embodiment ur3` on the UR3 dataset, smoke preset: 15 steps | "embodiment ur3, 15 steps"; 35.5 GiB of outputs | About 17 min end to end |
| `arena-smoke`: one Isaac Lab Arena episode with cameras | Isaac Sim renders on the job's GPU; logs only | Ran 8 min 40 s; about $1.21 |
| `arena-g1-velocity-eval --checkpoint <run id>`, on the full G1 run | Success rate 1.0 and fall rate 0.0 in all four Arena runs | 26 min 33 s capacity wait, ran 2 min 49 s; about $0.57 |

Each cost is what the CLI printed at the end of the run. It prices the running time plus the image pull at the
On-Demand list price. Where the CLI did not see the pull, it counts the entry's start-up allowance instead, 15
minutes for `isaac-lab-ppo`. Before a run, `pai edh catalog` and the dry run add the full allowance to the expected
time. For `gpu-check`, they show about $0.85 (an estimate).

## Run records and results

The run record is what pai saves about a run. Across the runs above:

- The run records name the EDH user as the owner. The EDH portal's AWS Batch page lists the jobs for that user.
- `--watch` exits 0 when a run succeeds and non-zero when it fails.
- `pai edh runs list`, `show`, `watch`, `logs`, `artifacts` and `cancel` ran with explicit run ids. Their options
  `--entry`, `--since`, `--tail`, `--include` and `--download` ran too. A canceled job uploaded its outputs so far.
- `pai edh runs show` of a G1 training run prints the next step:
  `pai edh run arena-g1-velocity-eval --checkpoint <run id> --watch`.
- Without AWS credentials, `runs show` has no result line, because the result is in the run record in Amazon S3.

Two known limits remain. `arena-g1-velocity-eval` writes no run record yet, because the image's Python cannot use
its boto3 in isolated mode. Its logs and report (`results/index.html`) are complete, with mean velocity errors of
0.083 to 0.127 (linear) and 0.062 to 0.077 (angular). `arena-smoke` keeps logs only: its image has no run recorder,
the small layer that saves a record, logs and outputs.

## Your own catalog entry

The walkthrough in [Bring your own job into the catalog](../catalog-onboarding.md) ran live on 2026-12-21. It used
the team entry `isaac-lab-ppo-ur10-reach`, which sets the UR10 reach task as its default.

| Step | Result |
|---|---|
| Write the entry, then `pai edh catalog validate --overlay team-catalog` and `pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json` | Tested live, also in the newcomer test |
| Apply `edh-on-aws/infra` with the team's lock (`catalog_lock_path`) | Tested live: 4 added, 2 changed; no EDH-side change and no new setup step |
| `pai edh run isaac-lab-ppo-ur10-reach --yes`, smoke preset | Tested live: ran 42 s, "iteration 9/10, mean reward -1.60"; uploaded `model_0.pt`, `model_9.pt` and `params/` |
| Lock a new image for an entry | Not tested live: the UR10 entry reuses the Isaac Lab image |
| The lock check for CI (`compile --check`), `edh.catalog.lock` in `config.json`, and team entries on EKS | Not tested live |

## Amazon EKS

The EKS test ran on 2026-12-21 on a PAI EKS cluster on Kubernetes 1.37, created by the Cosmos cluster root
(`cosmos-on-aws/infra`). The node pool is the cluster's GPU node group for EDH jobs.

| What ran | Result |
|---|---|
| Four applies in order: `edh-on-aws/infra`, the cluster root, `edh-on-aws/eks`, then the cluster root with EDH's visibility tag | Tested live |
| `pai edh init --refresh`, which writes the team's EKS settings | Tested live; its exact options are not recorded |
| `pai edh eks clusters` | Tested live: the cluster is ready, with its job profiles |
| `pai edh run gpu-check --backend eks --watch` | Tested live: "GPU NVIDIA L40S, CUDA 12.8"; the node pool scaled up from zero in 13 min 36 s; ran 3 s; about $0.75 |
| The admission policies, the rules that complete and check each job | Tested live: GPU limit, pool, tolerations, deadline, retries, and a service account without an API token |
| The EKS jobs page of the EDH portal | Tested live: it lists the job under `?namespace=edh-jobs`; without that query string the list looks empty |

The 13 minutes were mostly a wait for g6e capacity, and the $0.75 covers the node only. During the test, the
cluster's API endpoint was public and limited to a single address. The cluster root requires an explicit address
list, empty for a private-only endpoint. It refuses a list that opens the endpoint to every address. A private-only
endpoint is not tested live.

<!-- cosmos-status -->
Cosmos 3 Nano through EDH ran live once on 2026-12-22: `pai edh run cosmos3-nano-generate` through the EKS front door,
on a g6e.8xlarge (L40S, 46 GB). It waited 23 min 13 s for a GPU, then ran 29 min 22 s for about $3.47: 17 min to
stream and check the 53.8 GB weights archive, 50 s to start the model server, 11 min 21 s to generate 189 frames at
1280x720 (35 steps), and the upload. GPU memory peaked at 43.0 GB. `pai edh runs show` and
`pai edh runs artifacts --download` worked for this EKS run. The one-time setup before it also ran live: the job image
built in 6.5 min in the Cosmos image build project, and the weights build staged the archive in 8 min 20 s after the
two gated guardrail licences were accepted. Not tested live: the overlay example `cosmos3-super-generate`, local runs,
and a second clip on a warm node.

## Failed live, and why

| What failed | Why | What works instead |
|---|---|---|
| `isaac-lab-ppo --task Isaac-Lift-Cube-Franka-v0` on AWS Batch | The job image's Isaac Lab 3.0.0-beta2 looks for the Franka model at a path that NVIDIA's asset server no longer serves | The UR10 reach task in the cloud; `Isaac-Lift-Franka` on the desktop's Isaac Lab 3.0.0 |
| The Kit viewer on the G7 desktop (`--visualizer kit`) | It crashed after about 26 s with CUDA error 719 on the NVIDIA RTX PRO 4500 | `--visualizer newton_gl`, or training without a viewer |
| `pai groot upload` for the UR3 dataset | This older PAI command looks for the earlier CloudFormation Foundation stack | `aws s3 sync`, as in [the UR3 example](../example-ur3-arm.md) |

Task ids on the desktop's Isaac Lab 3.0.0 have no `-v0` suffix. The cloud image's Isaac Lab 3.0.0-beta2 keeps it.

## Not run yet

No live run is recorded for these (not tested live):

- Desktops: `pai edh desktop create` and `connect`, schedules, sharing (`pai edh share`), containers with GPUs, and
  image bakes.
- Desktop availability: workday hold (running on weekdays in a time window), on-demand and reserved desktops.
- The capacity fallback: trying the next instance size when AWS has no capacity for yours.
- Desktop software: add-ons, `--cancel`, `--logs`, an install refused on another user's desktop, and playing
  a cloud-trained policy back on the desktop.
- Training: pipelines (`g1-velocity-train-eval`, `gr00t-n17-g1-train-eval`), local runs (`--local`), the full GR00T
  fine-tune and offline model archives.
- Runs: `pai edh runs keep` and `rerun`, `@last` in place of a run id, plan files (`--from-plan`), and a launch from
  the EDH portal.
- Access: refusing a user outside the Batch user list, the list of EDH users who may see PAI's Batch jobs.
- Entries that are off by default: `gr00t-n16-finetune`, `gr00t-n17-finetune-4gpu`, and `arena-g1-dex3-eval`. The
  last one is not available yet: its image needs a change to its evaluation script.
- The overlay example `isaac-lab-ppo-anymal`.
- Setup options: a separate PAI network connected by peering, and PAI's own desktop stacks (`pai edh admin stack`).
- Shared tools: one copy of the pai CLI that every desktop shares (`pai edh env sync`).
- Tasks after the setup in [Keep it running](operations.md): a new portal certificate, a new PAI release, a policy
  revision swap, desktop image rollover and reservation end dates.
- More of those tasks: budget alerts, removing a component, the EDH blue/green upgrade and removing PAI.

OSMO is not connected to EDH; it stays a separate component.

## Defects the live runs found, all fixed

The offline checks missed these. Each is fixed in the code or in the documented setup.

| Where | What went wrong | Fix |
|---|---|---|
| Deployment | AWS Systems Manager refused step names with hyphens in the desktop documents | The step names use underscores |
| Deployment | `edh-on-aws/operator` could not attach one policy to several EDH roles | It accepts one policy on several roles |
| Deployment | The Foundation had no mode for an existing network | `network_mode = "existing"` puts it on PAI's subnets in EDH's network |
| Deployment | The desktop's pai CLI stage fetched Git LFS data | It checks out the CLI without that data |
| Deployment | The verify step ran each check's description instead of its command | It runs the command |
| Training | AWS Batch also checks `batch:TagResource` on the job queue and the job definition, and the definition by name | The submit policy allows them, limited to EDH's two tag keys and PAI's name prefix |
| Training | `pai edh runs logs` failed for a job that had not started | It says that the run has no log lines yet |
| Training | The first GR00T run got HTTP 401 from Hugging Face | Map the token with `catalog_secrets`; accept the license of `nvidia/Cosmos-Reason2-2B` with that Hugging Face account |
| EKS | The API server refused both admission policies: CEL literals of mixed types, and JSONPatch outside the mutation | Mixed values are typed explicitly; only the mutation builds JSONPatch values |
| EKS | Kubernetes refused the completed Job: `podReplacementPolicy` with the pod failure policy | The mutation sets `podReplacementPolicy` to `Failed` |
| EKS | The job-seconds cap (86400) was below the catalog's 24-hour entry plus its start-up time | The default cap is 93600 seconds |
| EKS | A LimitRange showed a change on every plan | Its defaults are stated |
| Desktop | The smoke test refused to start while someone was connected: EDH's DCV agent counted as a GPU process | The verify step ignores the DCV agent |
| Newcomer test | `pai edh doctor` failed a fresh computer that had no settings for EDH's EKS cluster | It warns instead and says how to get the settings |

## Offline checks

Offline checks are pre-checks: they never replace a live run. They use sanitized EDH 26.11.0 answers, AWS fakes
checked against the botocore models, and a local TLS stand-in.

| Check | Result |
|---|---|
| `pytest tests`: the `pai edh` commands, desktop documents, catalog, run recorder, ownership boundary, hygiene, and `shellcheck` when it is installed | 2325 pass and 35 are skipped on macOS (run 2026-12-21) |
| `terraform fmt` and `terraform validate` | Pass for every changed root; `foundation/infra` validates (recorded 2026-12-21) |

Of the 35 skipped tests, 1 needs Linux and 34 need a local Kubernetes API server (`PAI_EDH_KUBE_ASSETS`). Two more
tests call Terraform, so pytest skips them when Terraform is not installed.

`terraform test` uses mocked providers. Its recorded results, from 2026-12-21:

| Folder | Runs |
|---|---|
| `edh-on-aws/infra` (render the example documents first: `python3 -I edh-on-aws/desktop/render.py --example`) | 72 pass |
| `edh-on-aws/operator` | 10 pass |
| `edh-on-aws/eks` | 11 pass |
| `edh-on-aws/modules/eks-front-door` | 27 runs: 26 have a recorded pass, and 1 has no recorded result yet |
| `edh-on-aws/modules/eks-front-door/job-shape` | 4 pass |
| `edh-on-aws/modules/catalog-iam` | 5 pass |
| `isaac-lab-on-aws/infra` and `isaac-gr00t-on-aws/infra` | 3 pass each |
| `cosmos-on-aws/infra` | 20 pass |

## Check a new deployment yourself

Run these checks on your own deployment, in this order. The last column says whether the check itself ran in the
live test.

| Check | How | In the live test |
|---|---|---|
| The setup is complete | `pai edh doctor --aws` and `pai edh admin bundle verify --aws` exit 0 | Tested live for the doctor; not tested live for the runbook check |
| A fresh computer can start | `edh-on-aws/tests/newcomer/run.sh` exits 0 | Tested live |
| Your desktop gets the software | `pai edh desktop install <desktop>` passes; a re-run skips the finished stages; `--smoke --accept-eula` passes | Tested live |
| The desktop options you use work | Availability options, stop and start, capacity fallback, reserved desktops, containers with GPUs | Not tested live |
| A first job runs | `pai edh run gpu-check --watch` exits 0 | Tested live |
| Each deployed entry runs | One smoke run per entry succeeds, and `pai edh runs show <run id>` names you as the owner | Tested live for the entries above |
| The outputs come back | `pai edh runs artifacts <run id>` lists them | Tested live |
| Your EKS cluster takes jobs | `pai edh eks clusters` says ready, and `pai edh run gpu-check --backend eks --watch` exits 0 | Tested live |
| Outsiders are refused | A user outside the Batch user list cannot see or submit PAI's jobs | Not tested live |

When a check fails, `pai edh doctor` prints a fix for each failing check, and [Fix a problem](../troubleshooting.md)
covers the rest. Write down the results without environment values: the EDH release, the date, and pass or fail for
each check. Leave out account ids, names, addresses and run ids.

## Next

- [Validation status](../../README.md#validation-status)
- [All `pai edh` commands at a glance](../commands.md)
- [Fix a problem](../troubleshooting.md)
