# Train robot arms on your GPU desktop and watch them learn

Status (2026-12-21): [tested live](../../README.md#validation-status) on a G7 desktop. Playing back a policy trained
in the cloud is not tested live.

## What you get

64 Franka robot arms that learn to lift a cube, live in a window on your GPU desktop. In the live test the window
showed about 26 frames per second on a G7 desktop (NVIDIA RTX PRO 4500).

Your desktop runs Isaac Sim 6.2 and Isaac Lab 3.0, which the PAI install puts on it. Training there has no job
cost: you pay the desktop's hourly price while it runs.

## Before you start

- You can sign in: see [Start here](../../README.md#start-here) in the README.
- You have a running GPU desktop from the EDH portal: [Get a GPU desktop](../gpu-desktop.md).
- On your computer, your install identity: the AWS identity that may install the PAI software. For the first
  install, follow [Install the PAI software](../gpu-desktop.md#install-the-pai-software).

## Train and watch

1. On your computer, bring the PAI software on the desktop up to date. `pai edh desktop list` shows the name of
   your desktop.

   ```bash
   pai edh desktop install <desktop>   # tested live
   ```

   It sends PAI's install scripts through AWS Systems Manager, with your own AWS identity, and never installs a GPU
   driver. A re-run that changes nothing took under 2 minutes in the live test (abridged output):

   ```text
   Plan (setup revision <revision>):
     base        up to date
     isaacsim    up to date
     isaaclab    up to date
     containers  up to date
     pai         up to date
   Every stage is up to date; the run re-checks the desktop (a few minutes).
   ...
   Done in <time>. Open a new terminal, or sign out and in, to get the new commands: isaacsim, isaaclab, pai.
   ```

2. Open the desktop: in the EDH portal, go to My Virtual Desktops and choose Connect. The desktop opens in your
   browser; open a terminal there.

<!-- screenshot: 01-portal-desktops.png -->
> **Screenshot to come:** The EDH portal's My Virtual Desktops page, with a running G7 desktop and its Connect button.

3. In the desktop terminal, train 64 Franka arms with the Newton viewer: a window that shows the robots while they
   learn.

   ```bash
   # tested live
   isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
     --rl_library rsl_rl --task Isaac-Lift-Franka --num_envs 64 --max_iterations 300 --visualizer newton_gl
   ```

   The first start takes longer, because Isaac Sim builds its caches. Lines such as `Could not find git repository`
   are harmless. Then the Newton viewer opens with a grid of arms; drag with the mouse to turn the view.

<!-- screenshot: 03-desktop-terminal.png -->
> **Screenshot to come:** The desktop terminal, with Isaac Lab starting to train `Isaac-Lift-Franka`.

<!-- screenshot: 02-desktop-newton-franka.png -->
> **Screenshot to come:** The Newton viewer with a grid of 64 Franka arms learning to lift a cube.

> **Warning:** Close the viewer before you disconnect. EDH stops a desktop only when it is idle: nobody connected, CPU
> use under 15% and GPU use under 10%. An open viewer keeps the GPU busy, so the desktop keeps costing money.

4. When the training ends, close the viewer, then disconnect. For more ways to save, see
   [Keep the cost down](../gpu-desktop.md#keep-the-cost-down).

## Change the job

These are Isaac Lab's own options, so they use underscores.

| To | Change |
|---|---|
| Train without a window | Leave out `--visualizer` (tested live with 5 iterations) |
| Train more or fewer arms | `--num_envs 128` |
| Train for longer | `--max_iterations 1000` |
| Train another task | `--task <task id>` without the `-v0` suffix, for example `Isaac-Reach-UR10` (not tested live) |
| Avoid a crash | Never use `--visualizer kit`: it crashed with CUDA error 719 on the G7 desktop |

## Play back a policy trained in the cloud (not tested live)

Bring the policy from [Train a UR10 robot arm](train-ur10-reach.md) to the desktop, then play it in the viewer. The
install also put the `pai` CLI on the desktop, where `pai edh login` needs no flags. There, `pai` reads run outputs
through the desktop's shared machine role, which needs the optional read grant of the one-time setup.

```bash
pai edh runs artifacts <run id> --include 'rsl_rl/reach_ur10/*/model_999.pt' --download ~/runs/reach   # not tested live
# not tested live
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/play.py \
  --rl_library rsl_rl --task Isaac-Reach-UR10 --num_envs 32 \
  --checkpoint ~/runs/reach/rsl_rl/reach_ur10/<date>/model_999.pt --visualizer newton_gl
```

The cloud image trains with Isaac Lab 3.0.0-beta2 and the desktop runs 3.0.0, so the checkpoint may not load.

<!-- screenshot: 09-desktop-ur10-play.png -->
> **Screenshot to come:** The Newton viewer with 32 UR10 arms moving to their targets under the cloud-trained policy.

## If something goes wrong

| You see | Do this |
|---|---|
| `isaaclab-python: command not found` | Open a new terminal. If it stays, run the install of step 1 again |
| No window opens | Add `--visualizer newton_gl`: Isaac Lab 3.0 opens no window without it |
| `PAI desktop software is not deployed in this account and Region` (exit 4) | Set `AWS_DEFAULT_REGION` to EDH's Region. If that is right, apply `edh-on-aws/infra` with `enable_desktop_software = true` |
| A task id that ends in `-v0` is not found | Drop the `-v0`: the desktop's Isaac Lab 3.0.0 uses no suffix |
| `these AWS credentials belong to an EC2 instance role` (exit 3) | Run the install on your own computer, with your install identity |

More fixes: [Desktop and desktop-software problems](../troubleshooting.md#desktop-and-desktop-software-problems).

## Next

- [Get a GPU desktop with Isaac Sim and Isaac Lab](../gpu-desktop.md)
- [Train a UR10 robot arm to reach targets](train-ur10-reach.md)
- [All tutorials](README.md)
