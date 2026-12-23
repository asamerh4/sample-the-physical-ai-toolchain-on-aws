# Train robot arms on your GPU desktop and watch them learn

This trains 64 Franka robot arms to lift a cube in Isaac Lab on your EDH GPU desktop, and shows them learning live in
a window. The desktop runs Isaac Sim 6.2 and Isaac Lab 3.0, which the PAI Toolchain's desktop install puts on it.
Training there has no job cost: you pay the desktop's hourly price while it runs, and on a G7 desktop (NVIDIA RTX PRO
4500) the window shows about 26 frames per second.

You need:

- A running GPU desktop from the EDH portal, as in [Get a GPU desktop](../gpu-desktop.md).
- On your computer, the `pai` CLI signed in as in the [Quickstart](../../README.md#quickstart), and your install
  identity: the AWS identity that may install the PAI Toolchain's desktop software.
  [GPU desktops](../gpu-desktop.md#2-install-the-desktop-software) covers the first install.

## 1. Bring the desktop software up to date

On your computer, `pai edh desktop install` sends the PAI Toolchain's install scripts to the desktop through AWS
Systems Manager, with your own AWS identity. It never installs a GPU driver. `<desktop>` is the desktop's name, which
`pai edh desktop list` shows.

```bash
pai edh desktop install <desktop>
```

On a desktop that is already up to date, the plan shows every stage as up to date, and the run only re-checks the
desktop. That takes under 2 minutes.

```text
Plan (setup revision <revision>):
  base        up to date
  isaacsim    up to date
  isaaclab    up to date
  containers  up to date
  pai         up to date
```

It ends with:

```text
Done in <time>. Open a new terminal, or sign out and in, to get the new commands: isaacsim, isaaclab, pai.
```

## 2. Open the desktop

In the EDH portal, go to My Virtual Desktops and choose Connect. The desktop opens in your browser. Open a terminal
there.

<!-- screenshot: 01-portal-desktops.png -->

*Screenshot to come: the EDH portal's My Virtual Desktops page, with a running G7 desktop and its Connect button.*

## 3. Train with the viewer open

In the desktop terminal, train 64 Franka arms with the Newton viewer, a window that shows the robots while they learn.

```bash
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
  --rl_library rsl_rl --task Isaac-Lift-Franka \
  --num_envs 64 --max_iterations 300 \
  --visualizer newton_gl
```

The first start takes longer, because Isaac Sim builds its caches. Lines such as `Could not find git repository` are
harmless. Then the viewer opens with a grid of arms. Drag with the mouse to turn the view.

<!-- screenshot: 03-desktop-terminal.png -->

*Screenshot to come: the desktop terminal, with Isaac Lab starting to train `Isaac-Lift-Franka`.*

<!-- screenshot: 02-desktop-newton-franka.png -->

*Screenshot to come: the Newton viewer with a grid of 64 Franka arms learning to lift a cube.*

## 4. Close the viewer, then disconnect

EDH stops a desktop only when it is idle: nobody connected, CPU use under 15% and GPU use under 10%. An open viewer
keeps the GPU busy, so the desktop keeps costing money. When the training ends, close the viewer first, then
disconnect. [Keep the cost down](../gpu-desktop.md#keep-the-cost-down) has more ways to save.

## Change the settings

These are Isaac Lab's own options, so they use underscores. Leave out `--visualizer` to train without a window. Use
`--num_envs 128` to train more arms and `--max_iterations 1000` to train for longer. `--task <task id>` trains
another task, written without the `-v0` suffix, for example `Isaac-Reach-UR10`: on the G7 desktop it trained 64 arms
for 300 iterations in the Newton viewer in about 4 minutes.
Do not use `--visualizer kit`: it crashed with CUDA error 719 on the G7 desktop.

## Play back a policy trained in the cloud

This brings the policy from [Train a UR10 robot arm](train-ur10-reach.md) to the desktop and plays it in the viewer.
It has not run live yet. The cloud image trains with Isaac Lab 3.0.0-beta2 and the desktop runs 3.0.0, so the
checkpoint may not load.

The install also put the `pai` CLI on the desktop, where `pai edh login` needs no flags. There, `pai` reads run
outputs through the desktop's shared machine role. That needs the optional read policy of step OP-I4 in the setup
runbook, which step 4 of the
[one-time setup](../one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh) writes to
`edh-on-aws/infra/build/`.

1. In the desktop terminal, download the policy:

   ```bash
   pai edh runs artifacts <run id> \
     --include 'rsl_rl/reach_ur10/*/model_999.pt' \
     --download ~/runs/reach
   ```

2. Play it with 32 arms in the viewer:

   ```bash
   isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/play.py \
     --rl_library rsl_rl --task Isaac-Reach-UR10 --num_envs 32 \
     --checkpoint ~/runs/reach/rsl_rl/reach_ur10/<date>/model_999.pt \
     --visualizer newton_gl
   ```

<!-- screenshot: 09-desktop-ur10-play.png -->

*Screenshot to come: the Newton viewer with 32 UR10 arms moving to their targets under the cloud-trained policy.*

## If something goes wrong

- `isaaclab-python: command not found`: open a new terminal. If it stays, run the install of step 1 again.
- No window opens: add `--visualizer newton_gl`. Isaac Lab 3.0 opens no window without it.
- `PAI desktop software is not deployed in this account and Region` (exit 4): set `AWS_DEFAULT_REGION` to EDH's
  Region. If that is right, apply `edh-on-aws/infra` with `enable_desktop_software = true`.
- A task id that ends in `-v0` is not found: drop the `-v0`. The desktop's Isaac Lab 3.0.0 uses no suffix.
- `these AWS credentials belong to an EC2 instance role` (exit 3): run the install on your own computer, with your
  install identity.

More fixes are in [Desktop and desktop-software problems](../troubleshooting.md#desktop-and-desktop-software-problems).
