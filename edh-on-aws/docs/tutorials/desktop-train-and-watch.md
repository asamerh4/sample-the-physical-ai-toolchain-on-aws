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

![Isaac Lab starting to train in the desktop terminal](../images/desktop-isaac-lab-train-start.png)

*Isaac Lab starting in the desktop terminal, here for `Isaac-Reach-UR10` with 64 arms in the Newton viewer.*

<!-- screenshot: 02-desktop-newton-franka.png -->

*Screenshot to come: the Newton viewer with a grid of 64 Franka arms learning to lift a cube.*

## 4. Close the viewer, then disconnect

EDH stops a desktop only when it is idle: nobody connected, CPU use under 15% and GPU use under 10%. An open viewer
keeps the GPU busy, so the desktop keeps costing money. When the training ends, close the viewer first, then
disconnect. [Keep the cost down](../gpu-desktop.md#keep-the-cost-down) has more ways to save.

## Train a UR10 arm to reach targets

The same command trains a UR10 arm to move its tool to a target pose. On the G7 desktop, 64 arms trained for 300
iterations in the Newton viewer in about 4 minutes.

```bash
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
  --rl_library rsl_rl --task Isaac-Reach-UR10 \
  --num_envs 64 --max_iterations 300 \
  --visualizer newton_gl
```

![64 UR10 arms learning in the Newton viewer](../images/desktop-ur10-64-arms-learning.gif)

*64 UR10 arms learning in the Newton viewer. Each arm has its own target, the small frame of red, green and blue
lines.*

### Why a short training shakes

The 300 iterations end at a mean reward of -3.75. Played back, the arm reaches toward its target but keeps shaking.
The task punishes fast joint motion more and more as training goes on, and 300 iterations are too few to learn calm
motion. The cloud run in [Train a UR10 robot arm](train-ur10-reach.md) trains 4,096 arms for 1,000 iterations and
ends at 0.38.

![The UR10 policy after 300 iterations shakes](../images/desktop-ur10-short-training-shakes.gif)

*The policy after 300 iterations with 64 arms, played back with one arm: it reaches, but it never settles.*

### Train at the cloud's scale on the desktop

Leave out the viewer and train 4,096 arms. On the G7 desktop, 1,000 iterations took 8.3 minutes at about 293,000
steps per second and ended at a mean reward of 0.25. The checkpoints are in `~/logs/rsl_rl/reach_ur10/<date>/`.

```bash
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py \
  --rl_library rsl_rl --task Isaac-Reach-UR10 \
  --num_envs 4096 --max_iterations 1000
```

## Change the settings

These are Isaac Lab's own options, so they use underscores. Leave out `--visualizer` to train without a window. Use
`--num_envs 128` to train more arms and `--max_iterations 1000` to train for longer. `--task <task id>` trains
another task, written without the `-v0` suffix, for example `Isaac-Reach-UR10` as in
[Train a UR10 arm to reach targets](#train-a-ur10-arm-to-reach-targets).
Do not use `--visualizer kit`: it crashed with CUDA error 719 on the G7 desktop.

## Play back a policy trained in the cloud

This brings the policy from [Train a UR10 robot arm](train-ur10-reach.md) to the desktop and plays it in the viewer.
It ran live on the G7 desktop: the checkpoint that the cloud image's Isaac Lab 3.0.0-beta2 wrote loads in the
desktop's Isaac Lab 3.0.0.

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

2. Play it in the viewer, here with one arm:

   ```bash
   isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/play.py \
     --rl_library rsl_rl --task Isaac-Reach-UR10 --num_envs 1 \
     --checkpoint ~/runs/reach/rsl_rl/reach_ur10/<date>/model_999.pt \
     --visualizer newton_gl
   ```

![The cloud-trained UR10 policy in the Newton viewer](../images/desktop-ur10-cloud-policy.gif)

*The cloud-trained policy moves the UR10 to each new target in the Newton viewer on the desktop.*

Play also writes the policy as TorchScript and ONNX to `exported/` next to the checkpoint.
[Test a trained policy in Isaac Sim](test-a-policy-in-isaac-sim.md) runs that file in an Isaac Sim scene.

## If something goes wrong

- `isaaclab-python: command not found`: open a new terminal. If it stays, run the install of step 1 again.
- No window opens: add `--visualizer newton_gl`. Isaac Lab 3.0 opens no window without it.
- `PAI desktop software is not deployed in this account and Region` (exit 4): set `AWS_DEFAULT_REGION` to EDH's
  Region. If that is right, apply `edh-on-aws/infra` with `enable_desktop_software = true`.
- A task id that ends in `-v0` is not found: drop the `-v0`. The desktop's Isaac Lab 3.0.0 uses no suffix.
- `these AWS credentials belong to an EC2 instance role` (exit 3): run the install on your own computer, with your
  install identity.

More fixes are in [Desktop and desktop-software problems](../troubleshooting.md#desktop-and-desktop-software-problems).
