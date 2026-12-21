# What you can do with the EDH integration: workflows

The optional `edh-on-aws` component and the `pai edh` command-line tool (CLI) connect the Physical AI Toolchain (PAI)
to an existing Engineering Development Hub (EDH) cluster, and the diagrams below show what you can do with them, from
the one-time setup to GPU desktops, training jobs, pipelines and sharing. Each section has a status line, a short
explanation, the diagram and the exact commands it shows, and words in capitals, such as DESKTOP or RUN_ID, are
placeholders for your own values.

**Live-test status on 2026-12-21**

| Status | Meaning | In the diagrams |
|---|---|---|
| Tested on a live cluster | Ran on real infrastructure: a test account with an EDH 26.11.0 cluster | Green boxes inside a frame labelled Tested live, and what the status line of a section names as tested |
| Not yet tested live | Built and checked by the offline tests, but not yet tested end to end on real infrastructure | All other boxes and messages |
| Failed live | Ran on the live cluster and failed; the text says why | Named in the status line and the text, never in a green box |

Tested on a live cluster so far: the one-time setup with the Terraform roots `edh-on-aws/infra` and
`edh-on-aws/operator`, the PAI Foundation (PAI's shared buckets, image repositories and roles) on PAI subnets inside
EDH's network, the Isaac Lab and GR00T components with AWS Batch, the image lock and the job definitions of the
catalog entries that use the Isaac Lab and GR00T N1.7 images, `pai edh doctor --aws`, `pai edh login` on a desktop,
the read-only `pai edh catalog` and `pai edh desktop list`, `pai edh desktop install` on a G7 desktop, where every
stage and the verify step pass and a re-run skips the finished stages, an Isaac Lab task in the desktop's own Isaac
Lab, also in the Newton viewer, and these catalog runs through the Batch front door: `gpu-check`, `gpu-check-gr00t`,
`isaac-lab-ppo` with its smoke preset and with its full preset on the UR10 reach task, and a 15-step smoke fine-tune
of `gr00t-n17-finetune` on UR3 arm demonstrations. Their run records name the EDH user as the owner, the jobs appear
on the EDH portal's AWS Batch page for that user, `--watch` exits 0 when a run succeeds and non-zero when it fails,
and `pai edh runs list`, `show`, `watch`, `logs`, `artifacts`, also with `--include` and `--download`, and `cancel`
work on them with their run ids. Failed live: `isaac-lab-ppo` with the Franka lift task, which fails in the
catalog's Isaac Lab image, and Isaac Lab's Kit viewer on the G7 desktop, which crashed, as the section on a day on
the desktop explains. Not yet tested live: the other catalog entries, among them every Arena evaluation, the full
fine-tune of GR00T, `pai edh runs keep`, `@last` in place of a run id, the refusal of outsiders, pipelines, local
runs, the EKS front door with `pai edh eks clusters`, desktops created with `pai edh desktop create` with their
availability options and schedules, the install's add-ons, smoke test and cancel, and sharing. The
[validation status](../README.md#validation-status) has the details.

## From a new team to the first GPU desktop

Status: mixed. The green boxes in the frames labelled Tested live are tested on a live cluster. In the other boxes, `pai edh doctor --aws`, `pai edh login` on a desktop and creating a desktop in the EDH portal are tested on a live cluster too. The rest is not yet tested live.

Whoever installs EDH and PAI does the one-time setup once, with admin rights: `edh-on-aws/infra` creates only
PAI-owned resources and writes the steps for EDH's side, which the EDH and account administrators apply with their own
rights. The catalog images can be locked only once they are built and in Amazon ECR, so that step comes after the
components. PROJECT_NAME is the `project_name` of the PAI deployment: the lock command does not read it from the team
settings and otherwise assumes `physical-ai`, the name the live test used. After the setup, an EDH administrator adds
each engineer with one command, and engineers sign in once and serve themselves, with no ongoing operator.

```mermaid
flowchart LR
    subgraph SETUP["One-time setup, once per team, with admin rights"]
        direction TB
        S1["PAI administrator<br/>Write the team's EDH<br/>settings, read from<br/>EDH's own record<br/>pai edh init<br/>--cluster-id CLUSTER_ID<br/>--project<br/>DESKTOP_PROJECT"]
        subgraph SETLIVE["Tested live"]
            direction TB
            S2["PAI administrator<br/>Render the PAI desktop<br/>documents, then apply<br/>edh-on-aws/infra, which<br/>also writes the setup<br/>steps for EDH's side"]
            S3["EDH administrator<br/>Apply the AWS steps of<br/>the setup with the<br/>Terraform root<br/>edh-on-aws/operator.<br/>They add a PAI address<br/>range to EDH's network,<br/>a deny-only guardrail<br/>that protects PAI's<br/>resources, and PAI's<br/>policies on EDH's roles"]
            S4["PAI administrator<br/>Apply edh-on-aws/infra<br/>again for the PAI<br/>subnets, then deploy<br/>the PAI Foundation into<br/>that network and the<br/>Isaac Lab and GR00T<br/>components with<br/>AWS Batch"]
        end
        S5["Account and EDH<br/>administrators<br/>The PAI desktop user<br/>policy on the engineers'<br/>AWS identities, the PAI<br/>groups, and a desktop<br/>project with its budget<br/>and EDH's Ubuntu 24.04<br/>stack"]
        subgraph LOCKLIVE["Tested live"]
            direction TB
            S6["PAI administrator<br/>Lock the images of the<br/>entries you deploy by<br/>digest once they are<br/>in Amazon ECR, then<br/>apply edh-on-aws/infra<br/>again for their job<br/>definitions<br/>pai edh admin catalog<br/>images ENTRY_IDS<br/>--project-name<br/>PROJECT_NAME<br/>--build --write-lock"]
        end
        S7["PAI administrator<br/>Write the deployment's<br/>team settings, then<br/>check every step by<br/>its effect<br/>pai edh init --refresh<br/>pai edh admin bundle<br/>verify --aws<br/>pai edh doctor --aws"]
        S1 --> S2 --> S3 --> S4 --> S5 --> S6 --> S7
    end
    subgraph ONBOARD["Each new engineer, two commands and a check"]
        direction TB
        O1["EDH administrator<br/>Add the engineer. The<br/>initial password is<br/>shown once<br/>pai edh admin user add<br/>USER --email ADDRESS"]
        O2["Engineer<br/>Change the password in<br/>the portal, then sign<br/>in once<br/>pai edh login<br/>--user USER"]
        O3["Engineer<br/>A read-only check of<br/>everything you need<br/>pai edh doctor"]
        O1 --> O2 --> O3
    end
    subgraph DESK["The first GPU desktop, self-service"]
        direction TB
        D1["Engineer<br/>Create a private G6e<br/>or G7 desktop, workday<br/>hold by default, with<br/>the PAI software<br/>pai edh desktop create<br/>DESKTOP --install<br/>or create it in the<br/>EDH portal"]
        subgraph DESKLIVE["Tested live on a G7 desktop"]
            direction TB
            D2["EDH launches it on its<br/>Ubuntu 24.04 stack,<br/>and EDH's bootstrap<br/>sets up the NVIDIA<br/>GRID driver"]
            D3["The PAI software arrives<br/>through AWS Systems<br/>Manager Run Command,<br/>with your own AWS<br/>identity. For a desktop<br/>from the portal<br/>pai edh desktop install<br/>DESKTOP"]
        end
        D4["Open it in the Amazon<br/>DCV client<br/>pai edh desktop connect<br/>DESKTOP"]
        D1 --> D2 --> D3 --> D4
    end
    SETUP -->|"once per team"| ONBOARD
    ONBOARD -->|"each engineer"| DESK
    classDef tested fill:#2e7d3233,stroke:#2e7d32
    class S2,S3,S4,S6,D2,D3 tested
```

Commands:

```bash
pai edh init --cluster-id CLUSTER_ID --project DESKTOP_PROJECT
pai edh admin catalog images ENTRY_IDS --project-name PROJECT_NAME --build --write-lock
pai edh init --refresh
pai edh admin bundle verify --aws
pai edh doctor --aws
pai edh admin user add USER --email ADDRESS
pai edh login --user USER
pai edh doctor
pai edh desktop create DESKTOP --install
pai edh desktop install DESKTOP
pai edh desktop connect DESKTOP
```

## Install and update the PAI software on your desktop

Status: mixed. The green boxes in the frame labelled Tested live are tested on a live cluster, where every stage and the verify step pass on a G7 desktop and a re-run skips the finished stages in under 2 minutes; the other boxes are not yet tested live.

Engineers install the PAI desktop software themselves, with their own AWS identity, and the same command updates it
after a new PAI release, running only the stages whose revision changed. PAI's documents check EDH's own setup and
driver, and they never install a GPU driver, change the kernel or restart the desktop.

```mermaid
flowchart LR
    N1["New desktop: create it,<br/>wait for EDH's own<br/>setup, then install<br/>pai edh desktop create<br/>DESKTOP --install"]
    subgraph LIVE["Tested live on a G7 desktop"]
        direction TB
        I1["Existing desktop:<br/>install with your own<br/>AWS identity<br/>pai edh desktop install<br/>DESKTOP"]
        I2["The CLI finds it in<br/>your own EDH desktop<br/>list and sends PAI's<br/>documents through AWS<br/>Systems Manager Run<br/>Command, never through<br/>Amazon EC2 user data"]
        I3["Preflight: wait for<br/>EDH's bootstrap and<br/>check EDH's NVIDIA<br/>GRID driver. PAI never<br/>installs a driver"]
        I4["Five stages: base,<br/>isaacsim, isaaclab,<br/>containers and pai.<br/>Isaac Sim 6.2,<br/>Isaac Lab 3.0, rootless<br/>Podman with the NVIDIA<br/>Container Toolkit, and<br/>the pai CLI"]
        I5["Verify step, then done.<br/>A re-run skips the<br/>finished stages"]
        I1 --> I2 --> I3 --> I4 --> I5
    end
    W1["Check what is installed<br/>and what runs<br/>pai edh desktop install<br/>DESKTOP --status<br/>--follow<br/>pai edh desktop install<br/>DESKTOP --logs<br/>--step isaacsim"]
    X1["Add the ros2 and docker<br/>add-ons, and run a<br/>headless smoke test of<br/>Isaac Sim and Isaac Lab<br/>pai edh desktop install<br/>DESKTOP<br/>--addons ros2,docker<br/>pai edh desktop install<br/>DESKTOP --smoke<br/>--accept-eula"]
    U1["After a new PAI<br/>release, run the same<br/>install again: only the<br/>changed stages run<br/>pai edh desktop install<br/>DESKTOP"]
    R1["Run a stage fully<br/>again, or stop the<br/>running PAI job<br/>pai edh desktop install<br/>DESKTOP --repair<br/>--stages isaaclab<br/>pai edh desktop install<br/>DESKTOP --cancel"]
    N1 --> LIVE
    LIVE --> W1
    LIVE --> X1
    LIVE --> U1
    LIVE --> R1
    classDef tested fill:#2e7d3233,stroke:#2e7d32
    class I1,I2,I3,I4,I5 tested
```

Commands:

```bash
pai edh desktop create DESKTOP --install
pai edh desktop install DESKTOP
pai edh desktop install DESKTOP --status --follow
pai edh desktop install DESKTOP --logs --step isaacsim
pai edh desktop install DESKTOP --addons ros2,docker
pai edh desktop install DESKTOP --smoke --accept-eula
pai edh desktop install DESKTOP --repair --stages isaaclab
pai edh desktop install DESKTOP --cancel
```

## Keep the cost of your desktops down

Status: not yet tested live, apart from the read-only `pai edh desktop list`, which ran on a live cluster.

A stopped GPU instance gives its capacity back and may not start again at peak demand, so each desktop chooses how
firmly it holds its GPU, and engineers change schedules, stop and delete desktops and watch the desktop budget
themselves. Prices are On-Demand list prices before discounts, and a stopped desktop still pays for its disk.

```mermaid
flowchart TD
    C1{"How often do you<br/>use the desktop?"}
    C2["Workday hold<br/>The default. EDH starts<br/>it on weekday mornings<br/>and stops it when idle<br/>after the window<br/>pai edh desktop create<br/>DESKTOP"]
    C3["On-demand<br/>It starts when you ask,<br/>and EDH stops it once<br/>idle<br/>pai edh desktop create<br/>DESKTOP<br/>--availability on-demand"]
    C4["Reserved<br/>The team's capacity<br/>reservation, billed<br/>around the clock<br/>pai edh desktop create<br/>DESKTOP<br/>--availability reserved"]
    C5["Before you confirm, the<br/>CLI shows the hourly<br/>list price, and for<br/>workday hold the<br/>monthly estimate"]
    C6["Every evening: close<br/>Isaac Sim before you<br/>disconnect. A desktop<br/>whose GPU is busy at<br/>10 percent or more is<br/>never stopped as idle"]
    C7["Move the window, in<br/>the cluster's time zone<br/>pai edh desktop schedule<br/>DESKTOP<br/>--window 07:00-18:00"]
    C8["Away for days: switch<br/>to on-demand, so EDH<br/>does not start it<br/>again, stop it, and<br/>switch back later<br/>pai edh desktop schedule<br/>DESKTOP on-demand<br/>pai edh desktop stop<br/>DESKTOP<br/>pai edh desktop schedule<br/>DESKTOP workday"]
    C9["No longer needed:<br/>delete it, your home<br/>directory stays<br/>pai edh desktop delete<br/>DESKTOP"]
    C10["See your desktops with<br/>their availability and<br/>schedule, and the<br/>budget's use. EDH<br/>refuses new desktops<br/>once the budget is<br/>used up<br/>pai edh desktop list<br/>pai edh doctor"]
    C1 -->|"every workday"| C2
    C1 -->|"now and then"| C3
    C1 -->|"a start must never fail"| C4
    C2 --> C5
    C3 --> C5
    C4 --> C5
    C5 --> C6
    C5 --> C7
    C5 --> C8
    C8 --> C9
    C6 --> C10
    C7 --> C10
    C9 --> C10
```

Commands:

```bash
pai edh desktop create DESKTOP
pai edh desktop create DESKTOP --availability on-demand
pai edh desktop create DESKTOP --availability reserved
pai edh desktop schedule DESKTOP --window 07:00-18:00
pai edh desktop schedule DESKTOP on-demand
pai edh desktop stop DESKTOP
pai edh desktop schedule DESKTOP workday
pai edh desktop delete DESKTOP
pai edh desktop list
pai edh doctor
```

## Share a running desktop for a review

Status: not yet tested live.

Engineers share one of their own running desktops with a teammate, View Only for 1 hour by default, without handing
out a password. Because EDH 26.11.0 accepts sharing changes only from a portal sign-in, the CLI asks for your EDH
password once per change and keeps nothing.

```mermaid
sequenceDiagram
    autonumber
    actor Eng as Engineer
    participant CLI as pai edh CLI
    participant EDH as EDH portal
    actor Mate as Teammate
    Eng->>CLI: pai edh share grant DESKTOP --to TEAMMATE
    CLI->>EDH: find the desktop in my own list,<br/>with my EDH token
    CLI-->>Eng: View Only for 1 hour, only while<br/>I am connected, confirm
    CLI-->>Eng: ask for my EDH password,<br/>once for this change
    CLI->>EDH: one-time portal sign-in,<br/>create the share, sign out
    Note over CLI,EDH: EDH 26.11.0 accepts sharing changes only<br/>from a portal sign-in. The CLI keeps neither<br/>the password nor the session.
    CLI-->>Eng: shared until the end time,<br/>with its SHARE_ID
    Mate->>EDH: Shared with me in the portal,<br/>then connect
    Mate->>CLI: or, where EDH allows links<br/>pai edh share link SHARE_ID
    Note over Eng,Mate: To work together for 2 hours, sign out of AWS on the desktop first, then run<br/>pai edh share grant DESKTOP --to TEAMMATE<br/>--profile collaborate --for 2h
    Eng->>CLI: pai edh share list
    Eng->>CLI: pai edh share revoke SHARE_ID
    CLI->>EDH: one-time portal sign-in,<br/>end the share, sign out
```

Commands:

```bash
pai edh share grant DESKTOP --to TEAMMATE
pai edh share link SHARE_ID
pai edh share grant DESKTOP --to TEAMMATE --profile collaborate --for 2h
pai edh share list
pai edh share revoke SHARE_ID
```

## A day on the desktop: from Isaac Sim to a full run on AWS Batch

Status: mixed. The green boxes in the frames labelled Tested live are tested on a live cluster: an Isaac Lab task in the desktop's own Isaac Lab in the Newton viewer, `pai edh catalog`, and the full preset of `isaac-lab-ppo` with the UR10 reach task through the Batch front door, followed with `pai edh runs list`, `runs watch` and `runs logs` with its run id. Failed live: the Franka lift task in the catalog image, and Isaac Lab's Kit viewer on the G7 desktop, as the text below explains. The other boxes, among them the workday hold, the local runs and `pai edh runs keep`, are not yet tested live.

On a workday-hold desktop, an engineer explores in Isaac Sim and Isaac Lab, tries a short training run on the
desktop's GPU in the same container image that AWS Batch runs, and then runs the same catalog entry at full size on
AWS Batch through EDH. Submitting needs only the EDH sign-in, while reading the job log from Amazon CloudWatch Logs and
keeping outputs past their 14-day expiry need your own AWS identity. In the desktop's Isaac Lab,
`--visualizer newton_gl` opens the Newton OpenGL viewer, where you watch the robots while they train. The Kit viewer
(`--visualizer kit`) crashed on a live G7 desktop's NVIDIA RTX PRO 4500 GPU with CUDA error 719, so use the Newton
viewer there. A task that runs in the desktop's Isaac Lab 3.0.0 can still fail in the catalog image, which is built
on Isaac Lab 3.0.0-beta2: the Franka lift task `Isaac-Lift-Cube-Franka-v0` failed there on a live cluster, because
the image looks for the Franka robot model at a path that NVIDIA's asset server no longer serves.

```mermaid
flowchart LR
    subgraph DAY["On the desktop"]
        direction TB
        M1["Morning: EDH has<br/>already started your<br/>workday-hold desktop<br/>pai edh desktop connect<br/>DESKTOP"]
        M2["Explore scenes in<br/>Isaac Sim from its<br/>menu entry"]
        subgraph DAYLIVE["Tested live"]
            direction TB
            M3["Try your Isaac Lab<br/>tasks interactively in<br/>the desktop's own<br/>Isaac Lab, here<br/>Franka arms in the<br/>Newton viewer<br/>isaaclab-python<br/>/opt/isaaclab/current/<br/>scripts/<br/>reinforcement_learning/<br/>train.py<br/>--rl_library rsl_rl<br/>--task Isaac-Lift-Franka<br/>--num_envs 64<br/>--max_iterations 300<br/>--visualizer newton_gl"]
        end
        M1 --> M2 --> M3
    end
    subgraph LOCAL["Local runs on the desktop's GPU"]
        direction TB
        L1["See the exact container<br/>command, nothing starts<br/>pai edh run isaac-lab-ppo<br/>--local --dry-run"]
        L2["A short training run in<br/>the same image as the<br/>AWS Batch job<br/>pai edh run isaac-lab-ppo<br/>--local<br/>--max-iterations 50"]
        L3["Look at the results in<br/>your run folder<br/>pai edh runs show @last<br/>pai edh runs artifacts<br/>@last"]
        L4["Change one setting<br/>and run again<br/>pai edh runs rerun @last<br/>--local --set<br/>max_iterations=200"]
        L1 --> L2 --> L3 --> L4
        L4 -->|"until it looks right"| L3
    end
    subgraph CLOUD["Full size on AWS Batch through EDH"]
        direction TB
        subgraph CLOUDLIVE["Tested live"]
            direction TB
            B1["Check what you can run<br/>pai edh catalog"]
            B2["Full training of your<br/>task, here the UR10<br/>reach. EDH records you<br/>as the job's owner<br/>pai edh run isaac-lab-ppo<br/>--task Isaac-Reach-UR10-v0<br/>--preset full<br/>--max-iterations 1000<br/>--watch"]
            B3["Follow it later<br/>pai edh runs list<br/>pai edh runs watch<br/>RUN_ID"]
            B4["With your own AWS<br/>identity, read the log<br/>pai edh runs logs<br/>RUN_ID"]
        end
        B5["With your own AWS<br/>identity, keep the<br/>checkpoint past the<br/>14-day expiry<br/>pai edh runs keep @last"]
        B1 --> B2 --> B3 --> B4 --> B5
    end
    DAY --> LOCAL
    LOCAL -->|"ready for full size"| CLOUD
    classDef tested fill:#2e7d3233,stroke:#2e7d32
    class M3,B1,B2,B3,B4 tested
```

Commands:

```bash
pai edh desktop connect DESKTOP
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py --rl_library rsl_rl --task Isaac-Lift-Franka --num_envs 64 --max_iterations 300 --visualizer newton_gl
pai edh run isaac-lab-ppo --local --dry-run
pai edh run isaac-lab-ppo --local --max-iterations 50
pai edh runs show @last
pai edh runs artifacts @last
pai edh runs rerun @last --local --set max_iterations=200
pai edh catalog
pai edh run isaac-lab-ppo --task Isaac-Reach-UR10-v0 --preset full --max-iterations 1000 --watch
pai edh runs list
pai edh runs watch RUN_ID
pai edh runs logs RUN_ID
pai edh runs keep @last
```

## A catalog run goes through EDH's Batch front door and leaves a record, logs and outputs

Status: mixed. Tested on a live cluster: the smoke run shown here, which trained and uploaded its checkpoints, and the same path with `gpu-check`, `gpu-check-gr00t`, the full preset of `isaac-lab-ppo` and a smoke fine-tune of `gr00t-n17-finetune`. The runs went through EDH to PAI's queues and succeeded, their run records name the EDH user as the owner, `pai edh runs show`, `runs list`, `runs logs` and `runs artifacts`, also with `--download`, read them back with the run id, `--watch` exited 0 for a run that succeeded and non-zero for a run that failed, and `pai edh runs cancel` stopped a running job, whose outputs so far were uploaded. Not yet tested live: the refusal of outsiders, reading through the desktop's read grant, `@last` in place of the run id, and Ctrl-C while watching.

EDH takes the job's owner from the engineer's scoped EDH token, and its controller role submits to PAI's front-door
queue under PAI's tag-based submit policy; the job runs with its catalog entry's own role on PAI's GPU compute. The
run contract, a small layer that PAI adds to every catalog image, writes the run record, a heartbeat and log parts
to Amazon S3, tells the job where its outputs go and keeps the outputs of a failed run, and AWS Batch sends the job's
log lines to Amazon CloudWatch Logs. `pai edh runs` reads them back with the engineer's own AWS identity, or on a
desktop through the optional read grant that the one-time setup can give EDH's desktop role.

```mermaid
sequenceDiagram
    autonumber
    actor Eng as Engineer
    participant CLI as pai edh CLI
    participant EDH as EDH portal and<br/>controller role
    participant Batch as AWS Batch<br/>PAI's queue and GPU compute
    participant S3 as Amazon S3<br/>run records and outputs
    participant CW as Amazon<br/>CloudWatch Logs
    Eng->>CLI: pai edh run isaac-lab-ppo<br/>--preset smoke --watch
    CLI->>CLI: check the settings against the<br/>catalog, assign the run id
    CLI->>EDH: read the visible queues and job<br/>definitions, with my EDH token
    CLI-->>Eng: the plan with settings, time limit,<br/>expected cost and cap, confirm
    CLI->>EDH: submit the active revision of the<br/>job definition with a timeout,<br/>never an owner field
    EDH->>Batch: owner taken from my token, the<br/>controller role submits under PAI's<br/>submit policy, tagged with my<br/>EDH user and the cluster
    Note over EDH,Batch: The policy allows only PAI queues and<br/>job definitions that are visible to this<br/>cluster and protected. EDH cannot pass a<br/>role, the job role comes from the definition.
    Batch->>Batch: start the GPU job in PAI's private<br/>subnets, with the entry's job role<br/>and its image pinned by digest
    Batch->>S3: the run record, a heartbeat every<br/>minute and log parts every 5 minutes
    Batch->>CW: the job's log lines
    Batch->>S3: outputs under edh-runs/<br/>isaac-lab-ppo/RUN_ID/,<br/>metrics and the final status
    CLI->>EDH: watch my job listing,<br/>at most once a minute
    CLI-->>Eng: exit 0 when it succeeded, 10 when<br/>it failed. Ctrl-C stops watching,<br/>never the run
    Eng->>CLI: pai edh runs show RUN_ID<br/>pai edh runs logs RUN_ID<br/>pai edh runs artifacts RUN_ID
    CLI->>CW: read the job log,<br/>with my own AWS identity
    CLI->>S3: read the record and the outputs,<br/>with my own AWS identity or<br/>the desktop's read grant
```

Commands:

```bash
pai edh run isaac-lab-ppo --preset smoke --watch
pai edh runs show RUN_ID
pai edh runs logs RUN_ID
pai edh runs artifacts RUN_ID
```

## A pipeline trains a G1 walking policy, then scores it in Arena, and AWS Batch keeps the order

Status: not yet tested live.

The catalog pipeline `g1-velocity-train-eval` trains a walking policy for the Unitree G1 humanoid robot with Isaac Lab,
then scores it in Isaac Lab Arena. The CLI checks the whole pipeline first, pre-assigns both run ids and submits both
steps through EDH at once with an AWS Batch job dependency, so nothing has to keep running on your computer and EDH
Workflows are not used.

```mermaid
sequenceDiagram
    autonumber
    actor Eng as Engineer
    participant CLI as pai edh CLI
    participant EDH as EDH portal and<br/>controller role
    participant Batch as AWS Batch<br/>PAI's queue and GPU compute
    participant S3 as Amazon S3<br/>outputs bucket
    Eng->>CLI: pai edh pipeline show<br/>g1-velocity-train-eval
    CLI-->>Eng: the steps train and eval,<br/>and the parameter iterations
    Eng->>CLI: pai edh pipeline run<br/>g1-velocity-train-eval<br/>--set iterations=500 --watch
    CLI->>CLI: check entries, presets, input kinds<br/>and rules, pre-assign both run ids
    CLI-->>Eng: one plan with the expected<br/>cost and the cap, confirm
    Note over Eng,CLI: pai edh pipeline run<br/>g1-velocity-train-eval<br/>--set iterations=500 --dry-run<br/>prints this plan and the exact EDH<br/>forms, and submits nothing
    CLI->>EDH: submit step train,<br/>isaac-lab-ppo with preset full
    EDH->>Batch: the controller role submits it,<br/>owner taken from my token
    CLI->>EDH: submit step eval, arena-g1-velocity-eval,<br/>its checkpoint is the train run's outputs
    EDH->>Batch: the controller role submits it<br/>with a dependency on the train job
    Note over CLI,Batch: Both steps are submitted at once, so nothing<br/>has to keep running on my computer.<br/>pai edh pipeline cancel @last cancels<br/>the steps that are queued or running.
    Batch->>S3: step train writes the policy checkpoint<br/>under edh-runs/isaac-lab-ppo/TRAIN_RUN_ID/
    Batch->>Batch: start step eval only once step<br/>train has succeeded, else fail it
    Batch->>S3: step eval reads the checkpoint<br/>and writes the Arena report
    CLI->>EDH: watch both steps,<br/>at most once a minute
    CLI-->>Eng: exit 0 when every step succeeded,<br/>or 10 with the failed step
    alt every step succeeded
        Eng->>CLI: pai edh runs artifacts EVAL_RUN_ID<br/>pai edh runs keep TRAIN_RUN_ID<br/>both with my own AWS identity
    else a step failed
        Eng->>CLI: pai edh pipeline status @last<br/>pai edh pipeline resume @last --watch<br/>failed steps run again with new run ids
    end
```

Commands:

```bash
pai edh pipeline show g1-velocity-train-eval
pai edh pipeline run g1-velocity-train-eval --set iterations=500 --watch
pai edh pipeline run g1-velocity-train-eval --set iterations=500 --dry-run
pai edh runs artifacts EVAL_RUN_ID
pai edh runs keep TRAIN_RUN_ID
pai edh pipeline status @last
pai edh pipeline resume @last --watch
pai edh pipeline cancel @last
```

## Fine-tune GR00T N1.7 on your robot data, then evaluate it

Status: mixed. The green boxes in the frame labelled Tested live are tested on a live cluster through the Batch front door: `gpu-check-gr00t` passed on the GR00T compute, and the 15-step smoke fine-tune on the UR3 arm demonstrations succeeded and uploaded its checkpoint. The full fine-tune, `pai edh runs keep` and the Arena evaluation are not yet tested live.

An engineer proves the GR00T compute and the fine-tune path, trains NVIDIA GR00T N1.7 at full size on a LeRobot v2
dataset and keeps its outputs, then scores the checkpoint in Isaac Lab Arena. The smoke fine-tune uses the UR3 arm
demonstrations that the repository ships, converted to LeRobot v2 and copied to the team's datasets bucket in Amazon
S3. The embodiment must match the data: `ur3` for these, `g1_dex3` for the G1 Dex3 data that the Arena evaluation
needs. UR3_DATASET_URI and DATASET_URI are dataset prefixes in that bucket, for example
`s3://DATASETS_BUCKET/groot-data/DATASET/`: the job may read datasets only under `groot-data/` in the PAI datasets
bucket, unless the PAI administrator changes that read scope. Without the offline model archives, the job downloads
its models from Hugging Face, which needs a Hugging Face token: the PAI administrator stores it in AWS Secrets
Manager and maps it as `hf-token` in `catalog_secrets` of `edh-on-aws/infra`, and its Hugging Face account must have
accepted the licence of `nvidia/Cosmos-Reason2-2B`. Without the token the run fails with an authorization error from
Hugging Face. To keep everything, add `--all` to `pai edh runs keep`: without it, the command copies only the
model's safetensors files at the top level and the training metadata. The Arena G1 Dex3 evaluation, and with it the
pipeline `gr00t-n17-g1-train-eval`, stays off by default until its image gets a change and the PAI administrator
deploys it.

```mermaid
flowchart LR
    subgraph TUNE["Fine-tune on AWS Batch through EDH"]
        direction TB
        subgraph GLIVE["Tested live"]
            direction TB
            G1["Prove the GR00T compute<br/>and its GPU<br/>pai edh run<br/>gpu-check-gr00t --watch"]
            G2["Smoke fine-tune of 15<br/>steps on the UR3 arm<br/>demonstrations<br/>pai edh run<br/>gr00t-n17-finetune<br/>--embodiment ur3<br/>--dataset<br/>UR3_DATASET_URI<br/>--watch"]
        end
        G3["Full fine-tune on your<br/>LeRobot v2 dataset,<br/>here G1 Dex3 data<br/>pai edh run<br/>gr00t-n17-finetune<br/>--preset full<br/>--dataset DATASET_URI<br/>--embodiment g1_dex3<br/>--max-steps 5000"]
        G4["Follow it for hours.<br/>Ctrl-C stops watching,<br/>never the run<br/>pai edh runs watch @last"]
        G5["With your own AWS<br/>identity, keep all its<br/>outputs past the<br/>14-day expiry<br/>pai edh runs keep<br/>@last:gr00t-n17-finetune<br/>--all"]
        G1 --> G2 --> G3 --> G4 --> G5
    end
    subgraph EVAL["Evaluate in Isaac Lab Arena"]
        direction TB
        C1["Look for the evaluation<br/>entry, also the ones<br/>off by default<br/>pai edh catalog --all"]
        Q1{"Is arena-g1-dex3-eval<br/>deployed?"}
        E1["Score the checkpoint in<br/>10 Arena G1 episodes<br/>pai edh run<br/>arena-g1-dex3-eval<br/>--preset eval<br/>--checkpoint<br/>@last:gr00t-n17-finetune<br/>--watch"]
        E2["Next time, fine-tune<br/>and a quick Arena gate<br/>in one pipeline<br/>pai edh pipeline run<br/>gr00t-n17-g1-train-eval<br/>--set<br/>dataset=DATASET_URI<br/>--watch"]
        N1["Not yet: its image<br/>needs a change first,<br/>then the PAI<br/>administrator deploys it"]
        C1 --> Q1
        Q1 -->|"yes"| E1
        E1 --> E2
        Q1 -->|"not yet"| N1
    end
    TUNE --> EVAL
    classDef tested fill:#2e7d3233,stroke:#2e7d32
    class G1,G2 tested
```

Commands:

```bash
pai edh run gpu-check-gr00t --watch
pai edh run gr00t-n17-finetune --embodiment ur3 --dataset UR3_DATASET_URI --watch
pai edh run gr00t-n17-finetune --preset full --dataset DATASET_URI --embodiment g1_dex3 --max-steps 5000
pai edh runs watch @last
pai edh runs keep @last:gr00t-n17-finetune --all
pai edh catalog --all
pai edh run arena-g1-dex3-eval --preset eval --checkpoint @last:gr00t-n17-finetune --watch
pai edh pipeline run gr00t-n17-g1-train-eval --set dataset=DATASET_URI --watch
```

## Generate a video with Cosmos on the EKS front door, where your team offers one

Status: not yet tested live for the EKS front door, `pai edh eks clusters` included. Of its commands, `pai edh runs show`, `runs logs`, `runs artifacts --download` and `runs cancel` ran on a live cluster for AWS Batch runs, not yet for EKS runs.

Where the PAI administrator has connected a PAI Amazon Elastic Kubernetes Service (Amazon EKS) cluster to EDH,
engineers run catalog entries there with their EDH sign-in, from the CLI or the EDH portal, and admission policies in
the cluster give each job its GPU shape and refuse every other job. The entry `cosmos3-nano-generate` stays off by
default until its image gets an environment-driven change and the PAI administrator deploys it, and pipeline steps
cannot run on EKS yet. CLIP_URI is a reference video in the team's datasets bucket, by default under `groot-data/`.

```mermaid
flowchart TD
    subgraph YOU["Submit with your EDH sign-in"]
        direction TB
        K1["See the EKS clusters<br/>EDH shows you and the<br/>images of your team's<br/>profiles<br/>pai edh eks clusters<br/>pai edh eks images"]
        Q1{"Does your team<br/>offer a front door?"}
        N1["Not yet: ask the PAI<br/>administrator for a<br/>front door on a PAI EKS<br/>cluster. Every entry<br/>but Cosmos also runs<br/>on AWS Batch"]
        K2["Prove the path on EKS<br/>pai edh run gpu-check<br/>--backend eks --watch"]
        K3["Generate one clip from<br/>a reference video and a<br/>prompt. The prompt is<br/>visible in EDH's logs,<br/>so never confidential<br/>pai edh run<br/>cosmos3-nano-generate<br/>--backend eks --prompt<br/>'a robot picks a red cube'<br/>--input-clip CLIP_URI<br/>--watch"]
        K4["Or use the EDH portal's<br/>Amazon EKS Containers<br/>page with the values of<br/>pai edh catalog show<br/>cosmos3-nano-generate<br/>--portal"]
        K1 --> Q1
        Q1 -->|"no"| N1
        Q1 -->|"yes"| K2
        K2 --> K3
        K3 -.->|"or"| K4
    end
    subgraph BEHIND["Inside EDH and the PAI EKS cluster"]
        direction TB
        E1["EDH's controller role<br/>creates the Job in the<br/>edh-jobs namespace and<br/>labels it with you as<br/>its owner. It may<br/>manage only Jobs in<br/>that namespace"]
        E2["Admission policies<br/>complete the Job from<br/>its profile: the GPU<br/>limit, node pool and<br/>time limit. They refuse<br/>every other Job"]
        E3["The job restores the<br/>model weights offline,<br/>generates the clip and<br/>writes it to Amazon S3<br/>with the namespace's<br/>shared job role"]
        E1 --> E2 --> E3
    end
    subgraph RESULTS["Follow and collect"]
        direction TB
        K5["Follow it with your EDH<br/>sign-in<br/>pai edh eks list<br/>pai edh runs show @last"]
        K6["With your own AWS<br/>identity, read the log<br/>and download the clip<br/>pai edh runs logs @last<br/>pai edh runs artifacts<br/>@last --download DIR"]
        K7["Cancel a job you no<br/>longer need<br/>pai edh runs cancel @last"]
        K5 --> K6
        K5 -.->|"if needed"| K7
    end
    YOU --> BEHIND --> RESULTS
```

Commands:

```bash
pai edh eks clusters
pai edh eks images
pai edh run gpu-check --backend eks --watch
pai edh run cosmos3-nano-generate --backend eks --prompt 'a robot picks a red cube' --input-clip CLIP_URI --watch
pai edh catalog show cosmos3-nano-generate --portal
pai edh eks list
pai edh runs show @last
pai edh runs logs @last
pai edh runs artifacts @last --download DIR
pai edh runs cancel @last
```

## Related

- [Architecture](../README.md#architecture): the three architecture diagrams of the component
- [One-time setup guide](one-time-setup.md): the setup steps in order, with their owners and checks
- [User guide](user-guide.md): desktops, the PAI software on them, sharing and training for engineers
- [Run PAI training through EDH](training-jobs.md): the developer guide for catalog runs, local runs and pipelines
- [End-to-end example: a UR3 arm with GR00T](example-ur3-arm.md): from recorded demonstrations to a fine-tuned
  GR00T policy through EDH
- [Adoption guide](adoption.md): a new team from the decision to the first desktop, and day 2
- [Onboarding](onboarding.md): new users, the people who add them, and sign-in
