# Test a trained policy in Isaac Sim

This runs the UR10 reach policy from [Train a UR10 robot arm](train-ur10-reach.md) in an Isaac Sim scene on your GPU
desktop, outside Isaac Lab. The testbed puts a UR10 and a target frame into the scene and moves the target to a new
pose every 4 seconds. The policy moves the arm there in real time, and the terminal prints how close the arm got.
There is no job cost: you pay the desktop's hourly price while it runs.

![The cloud-trained policy moves the UR10 to each new target in Isaac Sim](../images/testbed-after-fix.gif)

*The cloud-trained policy drives the UR10 in Isaac Sim. The red, green and blue sticks are the target frame. The tool
ends within about 1 cm and a few degrees of it.*

You need:

- A GPU desktop with the PAI Toolchain's desktop software, as in
  [Train robot arms on your GPU desktop](desktop-train-and-watch.md). It has Isaac Sim in `/opt/isaacsim/current`.
- A UR10 reach policy: a run of `isaac-lab-ppo --task Isaac-Reach-UR10-v0` from
  [Train a UR10 robot arm](train-ur10-reach.md), or one you trained on the desktop.
- Internet access from the desktop: the testbed loads the UR10 model from NVIDIA's asset server.

## 1. Get the policy onto the desktop

The testbed runs the policy file that Isaac Lab's play.py exports, `exported/policy.pt`. Follow
[Play back a policy trained in the cloud](desktop-train-and-watch.md#play-back-a-policy-trained-in-the-cloud): it
downloads the checkpoint and plays it once. Close the viewer when the arm moves. Then check that the file is there:

```bash
ls ~/runs/reach/rsl_rl/reach_ur10/<date>/exported/
```

```text
policy.onnx  policy.pt
```

## 2. Run the testbed

1. Put [`ur10_policy_testbed.py`](../../examples/isaac-sim-testbed/ur10_policy_testbed.py) on the desktop, for
   example in `~/pai-testbed/`: clone this repository there, or upload the file through the DCV session.

2. In the desktop terminal, start it with Isaac Sim's Python:

   ```bash
   /opt/isaacsim/current/python.sh ~/pai-testbed/ur10_policy_testbed.py \
     --policy ~/runs/reach/rsl_rl/reach_ur10/<date>/exported/policy.pt \
     --smooth 0.5
   ```

The first start can take a few minutes while Isaac Sim builds its caches. Then the Isaac Sim window opens and the arm
starts to move. Every 4 seconds the terminal prints a line for the target the arm just had:

![The testbed's lines in the desktop terminal](../images/testbed-terminal.png)

*The terminal under the Isaac Sim window: how far the tool ended from the target, and how far each joint moved.*

On the G7 desktop, with the policy of the cloud run, the first 13 targets ended 0.4 to 2.0 cm and 1 to 7 degrees
from the target. Close the Isaac Sim window to stop the testbed, then close the terminal: an open Isaac Sim window
keeps the GPU busy, so EDH does not stop the desktop.

Options:

- `--targets 20` stops after 20 targets and prints a summary.
- `--headless` runs without a window, for a quick check.
- `--smooth 1.0` turns the smoothing off, to see the policy's raw actions.
- `--fast` runs as fast as the GPU allows instead of in real time.

## What the testbed has to match

A policy works only in the world it learned in. The first version of the testbed shook, and the tool missed the
target by up to 7 cm and 170 degrees. Five differences to the training caused that:

![The first version of the testbed: the arm shakes and misses the target's orientation](../images/testbed-before-fix.gif)

*The first version: the joint drives of the model file, faster than real time, a cube as the target, and the
target orientation in the wrong order.*

| What | In Isaac Lab training | In the testbed |
| --- | --- | --- |
| Target orientation | a quaternion in the order x, y, z, w | converted from Isaac Sim's order w, x, y, z |
| Joint drives | stiffness 800, damping 40, per radian | set to the same values, not the model file's 20,000 and 2,000 |
| Timing | physics every 1/60 s, the policy every second step | the same, paced to the clock |
| Actions | joint targets: start pose plus 0.5 times the action | the same, with optional smoothing |
| Target | resampled every 4 seconds | the same, shown as a frame |

1. **The quaternion order.** Isaac Lab 3 writes a quaternion as x, y, z, w. The Isaac Sim functions that place the
   target take and return w, x, y, z. Given w, x, y, z, the policy read a wrong target orientation: the wrists hardly
   turned, and the tool missed the orientation by up to 170 degrees. The testbed now converts the order, and a check
   at start-up confirms the order of Isaac Sim's functions. This fix made the difference.
2. **The joint drives.** The UR10 model file comes with stiff joint drives, 20,000 and 2,000 per radian. Isaac Lab's
   UR10 configuration trains with 800 and 40. The testbed sets the training's values on the arm.
3. **Real time.** Without pacing, Isaac Sim ran about 1.7 times faster than real time, so the motion looked jumpy.
   The testbed now waits for the clock after each physics step.
4. **Smoothing.** `--smooth 0.5` averages each action with the one before. That takes out most of the remaining
   jitter. The training has no such filter, so `--smooth 1.0` shows the policy as it is.
5. **A frame as the target.** A cube looks the same when it turns, so you cannot see where the tool should point.
   The target is now a frame of three sticks: x red, y green, z blue.

The inputs of the policy come from the run's `params/env.yaml`: 25 observations (the joint positions relative to the
start pose, the joint velocities, the target pose in the robot's base frame, and the last action) and 6 actions.

## Why the target always points down

`Isaac-Reach-UR10` trains for one family of orientations: the tool points down, and it turns about the vertical in
any direction. The testbed takes its targets from the same range, because the policy has never seen others. For
targets in any orientation, train a policy on that range first.

## Make a video from the scene

A screen recording of the testbed can be the reference clip of a Cosmos run, which draws a new scene around the
arm's motion. [Use your own clip](generate-a-video-with-cosmos.md#use-your-own-clip) shows how. The clip
`edh-on-aws/examples/cosmos-input-clips/isaac-sim-testbed-ur10.mp4` came from this testbed.

## If something goes wrong

- The testbed stops while it loads the policy: `exported/policy.pt` is missing. Play the checkpoint once with
  play.py, as in step 1.
- The window stays black or the arm does not appear: the desktop could not reach NVIDIA's asset server. Check the
  desktop's internet access.
- The arm shakes hard: check that the testbed prints `PhysX gains now: kp [[800.0, ...]] kd [[40.0, ...]]`. If the
  gains differ, the drives were not set.
- `check: Isaac Sim prim API takes w-x-y-z: False`: this Isaac Sim version uses another quaternion order. The policy
  then gets a wrong target orientation; adapt `policy_quat` in the script.

More fixes are in [Desktop and desktop-software problems](../troubleshooting.md#desktop-and-desktop-software-problems).
