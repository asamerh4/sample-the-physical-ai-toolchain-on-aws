# Get a GPU desktop with Isaac Sim and Isaac Lab

A GPU desktop is a private EDH desktop with Isaac Sim 6.2, Isaac Lab 3.0, rootless containers and the `pai` CLI. You
create it in the EDH portal, install the software from your computer, and pay for it while it runs.

<img src="images/architecture-gpu-desktops.png" alt="Diagram of a GPU desktop. EDH's portal and controller launch it, and the DCV client connects through EDH's DCV connection proxy. The pai CLI calls Systems Manager Run Command, whose agent runs the PAI Toolchain's install stages next to EDH's GRID driver. A box owned by the PAI Toolchain holds an optional image, Amazon S3, CloudWatch and ECR." width="1200"/>

EDH launches the desktop and manages its GPU driver, and the CLI installs the PAI Toolchain's software on it through
Systems Manager Run Command.

You need:

- A working EDH sign-in, as in [Sign in for the first time](onboarding.md#sign-in-for-the-first-time). Your EDH
  user is in the group `pai-users`, which opens the desktop project `pai` to you.
- The PAI Toolchain connected to your EDH cluster with the desktop software turned on
  (`enable_desktop_software = true`), as in the [one-time setup](one-time-setup.md).
- An install identity: an AWS identity that holds the policy `pai-dev-edh-<cluster id>-desktop-user`.

Keep the install identity apart from the identity that runs Terraform, because its policy denies every change to the
install scripts and would block the next apply. Section OP-A1 of the setup runbook, the file that step 4 of the
one-time setup writes to `edh-on-aws/infra/build/`, explains how to attach the policy.
[The identities you need](reference/security.md#the-identities-you-need) has the details.

## 1. Create the desktop in the EDH portal

EDH creates and runs the desktop, so you start in the EDH portal. EDH allows 4 Linux desktops per user, and stopped
desktops count.

1. In the EDH portal, open My Virtual Desktops and launch a new desktop with these choices:

   - Project: `pai`, unless your setup named the desktop project differently. This EDH project pays for your
     desktops. It is not the PAI Toolchain's `project_name` (default `physical-ai`).
   - Software stack, the OS image the desktop starts from: EDH's default Ubuntu 24.04 stack.
   - Instance type: one GPU, either `g6e.4xlarge` (the CLI's default) or a G7 size such as `g7.8xlarge`.
   - Disk size, if the form asks: 200 GiB or more, because the first install needs 80 GiB free.

2. Wait until the desktop shows Running. EDH then finishes its own setup on it, and the install in the next step
   waits up to 45 minutes for that. Meanwhile, you can [run your first job](training-jobs.md#run-your-first-job) from
   your computer.

<!-- screenshot: 01-portal-desktops.png -->

*Screenshot to come: the EDH portal's My Virtual Desktops page, with a running G7 desktop and its Connect button.*

## 2. Install the desktop software

The CLI sends the desktop install scripts to the desktop through AWS Systems Manager, under your own AWS identity,
so you run this step on your computer. The CLI refuses EC2 instance-role credentials, such as the desktop's shared
machine role, with exit 3.

1. Sign in to AWS as your install identity, for example through IAM Identity Center. These commands are an example
   and have not run live.

   ```bash
   aws sso login --profile <profile>
   export AWS_PROFILE=<profile>
   export AWS_DEFAULT_REGION=<region>
   ```

   `AWS_PROFILE` picks the identity. `AWS_DEFAULT_REGION` must be EDH's Region, because the CLI otherwise uses
   `us-east-2` from the repository's `config.json`, even when your AWS profile names another Region.

2. Install the software. `<desktop>` is the desktop's name in the portal.

   ```bash
   pai edh desktop install <desktop>
   ```

   It waits for EDH's setup if needed, prints a plan and runs the install stages in order: base, Isaac Sim, Isaac
   Lab, containers and the `pai` CLI. It exits 0 and ends with:

   ```text
   Done in <time>. Open a new terminal, or sign out and in, to get the new commands: isaacsim, isaaclab, pai.
   ```

A re-run skips every stage that is up to date. The install never installs a GPU driver, changes the kernel or
reboots. EDH manages the driver.

Ctrl-C stops the watching, not the install. On an on-demand desktop, stay connected during the first install,
because EDH may stop an idle desktop. The next install then resumes.

One install runs on a desktop at a time. A second one waits, and a third is refused with exit 8.

## 3. Check the install

The smoke test is a short, optional self-test. It starts Isaac Sim without a window and trains the task
`Isaac-Cartpole-Direct` for two iterations. It needs an idle GPU, so close Isaac Sim first.

```bash
pai edh desktop install <desktop> --smoke --accept-eula
```

It exits 0 when every check passes, and 9 when one fails. `--accept-eula` accepts NVIDIA's Omniverse license for the
smoke test's process only, so read the license first.

## 4. Open the desktop and train with Isaac Lab

1. In the EDH portal, open My Virtual Desktops and choose Connect. The desktop opens in your browser.

2. Open a terminal on the desktop, and train 64 Franka arms to lift a cube in the Newton viewer:

   ```bash
   isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
     --rl_library rsl_rl --task Isaac-Lift-Franka \
     --num_envs 64 --max_iterations 300 \
     --visualizer newton_gl
   ```

   The Newton viewer opens with a grid of 64 arms. Lines such as `Could not find git repository` are harmless.

<!-- screenshot: 02-desktop-newton-franka.png -->

*Screenshot to come: the Newton viewer with a grid of 64 Franka arms learning to lift a cube.*

Keep `--visualizer newton_gl`. The Kit viewer, `--visualizer kit`, failed on a G7 desktop with CUDA error 719.
Without `--visualizer`, Isaac Lab 3.0 opens no window.

Task ids on the desktop have no `-v0` suffix. The desktop runs Isaac Lab 3.0.0, while the cloud image runs
3.0.0-beta2, which keeps the suffix.

[Train robot arms on your GPU desktop and watch them learn](tutorials/desktop-train-and-watch.md) goes further.

The install also puts the `pai` CLI on the desktop, but your computer stays the main place to run it. On the
desktop, `pai edh login` asks only for your user name and password, because the portal, cluster and pin come from
`/etc/pai/config.json`.

## Who owns the software on the desktop

You have full control of your desktop, by design. The install hands the current Isaac Sim and Isaac Lab trees, in
`/opt/isaacsim` and `/opt/isaaclab`, to you as the desktop owner. You can change them, and Isaac Sim and Isaac Lab
can save their settings there.

Later installs run code from these trees, so you are in effect the administrator of your own desktop.
[On the desktop](../desktop/README.md#on-the-desktop) lists every folder and its owner.

## Choose an availability option

A stopped GPU instance gives its capacity back, so at busy times it may not start again. Each desktop therefore has
one of three availability options, which differ in what you pay and in which starts can fail at peak demand. None of
them has run live.

Workday hold is the CLI's default. The desktop runs Monday to Friday, 08:00-19:00 UTC, and after the window it stops
once idle. You pay for the window's hours, about 231 a month (an estimate), and only the morning start can fail.
Inside the window, EDH restarts a desktop that you stopped by hand after about 2 hours. Workday hold bills these
hours every weekday, used or not, so switch a desktop that you use now and then to on-demand.

An on-demand desktop runs only when you start it, and it stops once idle. You pay only for the hours it runs, but
every start can fail.

A reserved desktop starts in a capacity reservation that the PAI Toolchain owns. You pay for the reservation around
the clock, and the desktop always starts while the reservation lasts. It needs a reservation first, as described in
[Reserved desktops](reference/operations.md#reserved-desktops-and-their-reservations).

To see a desktop's schedule, run the command below. A desktop that you made in the portal has EDH's own default
schedule.

```bash
pai edh desktop schedule <desktop>
```

To switch the desktop to on-demand:

```bash
pai edh desktop schedule <desktop> on-demand
```

To set workday hold with another window, in the cluster's time zone:

```bash
pai edh desktop schedule <desktop> --window 07:00-18:00
```

## Keep the cost down

- Close Isaac Sim before you disconnect. EDH treats a desktop as idle only when nobody is connected, CPU use is under
  15% and GPU use is under 10%.
- Stop a desktop that you are not using. A stopped desktop still pays for its disk.
- Delete a desktop that you no longer need. Your home directory stays.
- Run `pai edh doctor` to see how much of the desktop budget is used. EDH refuses new desktops at 100%.

Prices that the CLI shows are On-Demand list prices, before discounts, storage and data transfer.

## Manage your desktop from your computer

The EDH portal does most of this too. Apart from `pai edh desktop list`, these commands have not run live.

### Create, stop, start and delete

List your desktops:

```bash
pai edh desktop list
```

Create a desktop with the desktop software. It gets workday hold and a 200 GiB disk. This needs your install
identity, so without one, leave out `--install`.

```bash
pai edh desktop create <desktop> --install
```

Stop a desktop. Its disk stays.

```bash
pai edh desktop stop <desktop>
```

Start it again. When AWS has no capacity for your size, `start` offers the next allowed size and tries once more.
`--no-fallback` turns this capacity fallback off. The rules are in
[Desktop availability, stacks and capacity fallback](reference/configuration.md#desktop-availability-stacks-and-capacity-fallback).

```bash
pai edh desktop start <desktop> --wait
```

Delete a desktop. Your home directory stays.

```bash
pai edh desktop delete <desktop>
```

Open a desktop in the Amazon DCV client:

```bash
pai edh desktop connect <desktop>
```

### Share a desktop

`share grant` and `share revoke` ask for your EDH password once, because EDH 26.11.0 accepts sharing changes only
from a portal sign-in. The CLI keeps neither the password nor the session.

Share a desktop with a teammate, View Only for 1 hour:

```bash
pai edh share grant <desktop> --to <teammate>
```

Or work on it together for 2 hours:

```bash
pai edh share grant <desktop> --to <teammate> --profile collaborate --for 2h
```

Keep AWS credentials off a desktop that you share in Collaborate mode. A cached AWS sign-in sits in your home
directory, which all your desktops share, so sign out with `aws sso logout` first.

To end a share, list your shares and revoke one by its id:

```bash
pai edh share list
pai edh share revoke <share id>
```

### Add software and follow an install

Add ROS 2 or Docker:

```bash
pai edh desktop install <desktop> --addons ros2,docker
```

See what is installed, and what runs now:

```bash
pai edh desktop install <desktop> --status
```

Read the log of one install step, for example `isaacsim`:

```bash
pai edh desktop install <desktop> --logs --step isaacsim
```

Stop a running install:

```bash
pai edh desktop install <desktop> --cancel
```

More for the desktop: [containers on desktops](../containers/README.md), [a shared `pai` in `/apps`](../env/README.md)
and [baked desktop images](../images/pai-isaacsim6/README.md).

## Update the `pai` CLI on your desktop

The desktop's `pai` CLI comes from the commit that your site file pins in `pai_cli.commit`. The site file is the
`~/pai-site.json` from [step 3 of the one-time setup](one-time-setup.md#3-enter-your-edh-clusters-connection-details),
and [The site file](../desktop/README.md#the-site-file) describes its keys. An update that changes only the pin has
not run live.

1. Push the new commit to the repository that `pai_cli.repository` names. The desktop fetches it from there.

2. Edit `~/pai-site.json` and set `commit` to the commit's full 40-character id, which `git rev-parse HEAD` prints:

   ```json
   "pai_cli": { "repository": "https://github.com/<org>/<repository>.git", "commit": "<git rev-parse HEAD>" }
   ```

3. Generate the desktop install scripts again. They go to `edh-on-aws/desktop/build/`, which Git ignores.

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site ~/pai-site.json
   ```

4. Deploy them with the identity that applies Terraform. This updates the install scripts in AWS Systems Manager.

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

5. Install again with your install identity. Only the `pai` stage runs again, because the commit is part of that
   stage's revision.

   ```bash
   pai edh desktop install <desktop>
   ```

## If something goes wrong

- `PAI desktop software is not deployed in this account and Region` (exit 4): set `AWS_DEFAULT_REGION` to EDH's
  Region. If that is right, apply `edh-on-aws/infra` with `enable_desktop_software = true`.
- `these AWS credentials belong to an EC2 instance role`, or AccessDenied (exit 3): sign in with your install
  identity on your computer, then run the install again.
- `EDH is still setting up <desktop>`, then exit 6 after 45 minutes: run the install again later. If EDH's setup
  never finishes, delete the desktop and create a new one.
- `only <n> GiB free on /, this run needs 80 GiB` (exit 5): create a new desktop with a 200 GiB disk, and install
  there.
- `GPU busy` in the smoke test (exit 9): close Isaac Sim and any training run, then run the smoke test again.

More in [Desktop and desktop-software problems](troubleshooting.md#desktop-and-desktop-software-problems). The exit
codes are listed in [Scripts, agents and exit codes](commands.md#scripts-agents-and-exit-codes).
