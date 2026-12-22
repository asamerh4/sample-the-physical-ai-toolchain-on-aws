# Get a GPU desktop with Isaac Sim and Isaac Lab

Status (2026-12-21): [partly tested live](../README.md#validation-status). Tested live: a desktop made in the EDH
portal, the install from your computer, the smoke test and training in the Newton viewer. Not tested live: creating,
scheduling, sharing and resizing desktops from the command line.

## What you get

A private GPU desktop with Isaac Sim 6.2, Isaac Lab 3.0, rootless containers and the `pai` CLI, billed while it
runs. In the live test, the Isaac Sim part of the install took about 6 minutes, and a re-run that changed nothing
took under 2 minutes.

## Before you start

EDH (Engineering Development Hub) is the portal in your AWS account that runs your desktops and jobs. PAI, the
Physical AI Toolchain in this repository, adds the software. You need:

- A working sign-in: [Start here](../README.md#start-here). Your EDH user is in the group `pai-users`, which opens
  the PAI desktop project to you.
- PAI connected to your EDH cluster, with the desktop software turned on ([one-time setup](one-time-setup.md)).
- An **install identity**: an AWS identity with the install permission, kept apart from the identity that runs
  Terraform. The setup runbook gives it this permission (runbook step OP-A1)
  ([The identities you need](reference/security.md#the-identities-you-need)).

## Create your desktop in the EDH portal

1. In the EDH portal, open My Virtual Desktops and launch a new desktop with these choices:

   | Choice | Pick |
   |---|---|
   | Project | The PAI desktop project: `pai`, unless your setup named another one |
   | Software stack, the OS image it starts from | EDH's default Ubuntu 24.04 stack |
   | Instance type | One GPU: `g6e.4xlarge` (pai's default), or a G7 size such as `g7.8xlarge` (tested live) |
   | Disk size, if the form asks | 200 GiB or more: the first install needs 80 GiB free |

   This project is the EDH desktop project, which pays for your desktops. It is not the PAI `project_name` (default
   `physical-ai`).

2. Wait until the desktop shows Running. EDH then finishes its own setup on it, and the install below waits up to
   45 minutes for that. Meanwhile, run your first job from your computer
   ([Your first job](training-jobs.md#your-first-job)).

<!-- screenshot: 01-portal-desktops.png -->
> **Screenshot to come:** The EDH portal's My Virtual Desktops page, with a running G7 desktop and its Connect button.

EDH allows 4 Linux desktops per user, and stopped desktops count.

## Install the PAI software

Run these steps on your computer. `pai edh desktop install` sends PAI's install scripts to the desktop through AWS
Systems Manager, under your own AWS identity. It refuses EC2 instance-role credentials, such as the desktop's
shared machine role (exit 3).

1. Sign in to AWS with your install identity, for example through IAM Identity Center:

   ```bash
   aws sso login --profile <profile>    # not tested live
   export AWS_PROFILE=<profile>         # not tested live
   export AWS_DEFAULT_REGION=<region>   # not tested live
   ```

   `AWS_PROFILE` picks the identity, and `AWS_DEFAULT_REGION` must be EDH's Region. Otherwise pai uses `us-east-2`
   from the repository's `config.json`, even when your AWS profile names another Region.

2. Install the software, with the desktop's name from the portal:

   ```bash
   pai edh desktop install <desktop>   # tested live
   ```

   It waits for EDH's setup if needed, prints a plan, and runs the install steps (stages) in order: base, Isaac Sim,
   Isaac Lab, containers and the pai CLI. It ends with `Done in <time>. Open a new terminal, or sign out and in, to
   get the new commands: isaacsim, isaaclab, pai.` and exits 0.

- A re-run skips every stage that is up to date.
- The install never installs a GPU driver, changes the kernel or reboots. EDH manages the driver.
- Ctrl-C stops the watching, not the install. On an on-demand desktop, stay connected during the first install:
  EDH may stop an idle desktop, and the next install then resumes.

## Check the install with the smoke test

The smoke test is a short self-test, and it is optional. It needs an idle GPU, so close Isaac Sim first.

```bash
pai edh desktop install <desktop> --smoke --accept-eula   # tested live
```

It starts Isaac Sim without a window and trains the task `Isaac-Cartpole-Direct` for two iterations. It exits 0 when
every check passes, and 9 when one fails. `--accept-eula` accepts NVIDIA's Omniverse license for the smoke test's
process only, so read the license first.

## Your desktop is yours

You have full control of your desktop, by design. The install hands the current Isaac Sim and Isaac Lab trees, in
`/opt/isaacsim` and `/opt/isaaclab`, to you as the desktop owner.

You can change them, and Isaac Sim and Isaac Lab can save their settings there. Later installs run code from these
trees, so you are in effect the administrator of your own desktop.

One PAI install runs on a desktop at a time. A second one waits, and a third is refused (exit 8).
[On the desktop](../desktop/README.md#on-the-desktop) lists every folder and its owner.

## Open the desktop and train with Isaac Lab

1. In the EDH portal, open My Virtual Desktops and choose Connect. The desktop opens in your browser.

2. Open a terminal on the desktop, and train 64 Franka arms to lift a cube in the Newton viewer:

   ```bash
   # tested live
   isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
     --rl_library rsl_rl --task Isaac-Lift-Franka --num_envs 64 --max_iterations 300 --visualizer newton_gl
   ```

   The Newton viewer opens with a grid of 64 arms. In the live test, it showed about 26 frames per second on a G7
   desktop. Lines such as `Could not find git repository` are harmless.

<!-- screenshot: 02-desktop-newton-franka.png -->
> **Screenshot to come:** The Newton viewer with a grid of 64 Franka arms learning to lift a cube.

- Use `--visualizer newton_gl`. The Kit viewer, `--visualizer kit`, failed live on a G7 desktop with CUDA error 719.
- Without `--visualizer`, Isaac Lab 3.0 opens no window.
- Task ids on the desktop have no `-v0` suffix. The desktop runs Isaac Lab 3.0.0; the cloud image runs 3.0.0-beta2,
  which keeps the suffix.

[Train robot arms on your GPU desktop and watch them learn](tutorials/desktop-train-and-watch.md) goes further.

The install also puts a `pai` CLI on the desktop. Your computer stays the main place to run `pai`, as these guides
describe. On the desktop, `pai edh login` asks only for your user name and password: the portal, cluster and pin
come from `/etc/pai/config.json` (tested live).

## Choose how your desktop holds its GPU (not tested live)

A stopped GPU instance gives its capacity back, so at busy times it may not start again. Each desktop has one of
three availability options:

| Option | What happens | What you pay | A start at peak demand |
|---|---|---|---|
| Workday hold (pai's default) | Runs Monday to Friday, 08:00-19:00 UTC; after the window, it stops once idle | The window's hours: about 231 a month (an estimate) | Only the morning start can fail |
| On-demand | Runs only when you start it; it stops once idle | Only the hours it runs | Every start can fail |
| Reserved | Starts in a capacity reservation that PAI owns | The reservation, around the clock | Always starts while the reservation lasts |

Inside the window, EDH restarts a desktop that you stopped by hand after about 2 hours. A desktop that you made in
the portal has EDH's own default schedule: the first command below shows it.

> **Warning:** Workday hold bills the window's hours every weekday, used or not. Switch a desktop that you use now and
> then to on-demand.

```bash
pai edh desktop schedule <desktop>                        # not tested live
pai edh desktop schedule <desktop> on-demand              # not tested live
pai edh desktop schedule <desktop> --window 07:00-18:00   # not tested live
```

The first command shows the schedule. The second switches to on-demand. The third sets workday hold with another
window, in the cluster's time zone.

A reserved desktop needs a reservation first:
[Reserved desktops](reference/operations.md#reserved-desktops-and-their-reservations).

## Keep the cost down

- Close Isaac Sim before you disconnect. EDH treats a desktop as idle only when nobody is connected, CPU use is under
  15% and GPU use is under 10%.
- Stop a desktop that you are not using. A stopped desktop still pays for its disk.
- Delete a desktop that you no longer need. Your home directory stays.
- Run `pai edh doctor` (tested live) to see how much of the desktop budget is used. EDH refuses new desktops at 100%.

Prices that pai shows are On-Demand list prices, before discounts, storage and data transfer.

## Manage your desktop from your computer (not tested live)

The EDH portal does most of this too. From your computer:

| You want to | Run |
|---|---|
| See your desktops (tested live) | `pai edh desktop list` |
| Stop a desktop; its disk stays | `pai edh desktop stop <desktop>` |
| Start it again | `pai edh desktop start <desktop> --wait` |
| Delete it; your home directory stays | `pai edh desktop delete <desktop>` |
| Create a desktop with the PAI software | `pai edh desktop create <desktop> --install` |
| Open it in the Amazon DCV client | `pai edh desktop connect <desktop>` |
| Share it, View Only for 1 hour | `pai edh share grant <desktop> --to <teammate>` |
| Work on it together for 2 hours | `pai edh share grant <desktop> --to <teammate> --profile collaborate --for 2h` |
| See your shares, then end one | `pai edh share list`, then `pai edh share revoke <share id>` |
| Add ROS 2 or Docker | `pai edh desktop install <desktop> --addons ros2,docker` |
| See what is installed, and what runs now | `pai edh desktop install <desktop> --status` |
| Read the log of one install step | `pai edh desktop install <desktop> --logs --step isaacsim` |
| Stop a running install | `pai edh desktop install <desktop> --cancel` |

- `create --install` makes a workday-hold desktop with a 200 GiB disk. It needs your install identity; without one,
  leave out `--install`.
- When AWS has no capacity for your size, `start` offers the next allowed size and tries once more. This is the
  capacity fallback, and `--no-fallback` turns it off. The rules are in
  [Desktop availability, stacks and capacity fallback](reference/configuration.md#desktop-availability-stacks-and-capacity-fallback).
- `share grant` and `share revoke` ask for your EDH password once, because EDH 26.11.0 accepts sharing changes only
  from a portal sign-in. pai keeps neither the password nor the session.
- Keep AWS credentials off a desktop that you share in Collaborate mode.
- More for the desktop: [PAI containers](../containers/README.md), [one shared `pai` CLI](../env/README.md) and
  [a desktop image with the software on it](../images/pai-isaacsim6/README.md). The exit codes are in
  [Scripts, agents and exit codes](commands.md#scripts-agents-and-exit-codes).

## Update the pai CLI on your desktop

The desktop's `pai` comes from the commit that your site file pins in `pai_cli.commit`. The
[site file](../desktop/README.md#the-site-file) is the desktop-software settings file that you made in the one-time
setup.

1. In your site file, set `pai_cli.commit` to the new commit, with its full 40-character id (`git rev-parse HEAD`
   prints it). Push that commit first: the desktop fetches it from the repository that `pai_cli.repository` names.

2. Render the install scripts again:

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site <site file>   # tested live
   ```

   It writes them to `edh-on-aws/desktop/build/`, which Git ignores.

3. Deploy them, with the identity that applies Terraform:

   ```bash
   terraform -chdir=edh-on-aws/infra apply   # tested live
   ```

   It updates PAI's install scripts in AWS Systems Manager.

4. Install again, with your install identity:

   ```bash
   pai edh desktop install <desktop>   # tested live
   ```

   Only the `pai` stage runs again, because the commit is part of that stage's revision. Each command is tested
   live; an update that changes only the pin is not tested live.

## If something goes wrong

| You see | Do this |
|---|---|
| `PAI desktop software is not deployed in this account and Region` (exit 4) | Set `AWS_DEFAULT_REGION` to EDH's Region. If that is right, apply `edh-on-aws/infra` with `enable_desktop_software = true` |
| `these AWS credentials belong to an EC2 instance role`, or AccessDenied (exit 3) | Sign in with your install identity on your computer, then run the install again |
| `EDH is still setting up <desktop>`, then exit 6 after 45 minutes | Run the install again later. If EDH's setup never finishes, delete the desktop and create a new one |
| `only <n> GiB free on /, this run needs 80 GiB` (exit 5) | Create a new desktop with a 200 GiB disk, then install there |
| `GPU busy` in the smoke test (exit 9) | Close Isaac Sim and any training run, then run the smoke test again |

More: [Desktop and desktop-software problems](troubleshooting.md#desktop-and-desktop-software-problems).

## Next

- [Train robot arms on your GPU desktop and watch them learn](tutorials/desktop-train-and-watch.md)
- [Train and evaluate on AWS with your EDH sign-in](training-jobs.md)
- [Fix a problem](troubleshooting.md)
