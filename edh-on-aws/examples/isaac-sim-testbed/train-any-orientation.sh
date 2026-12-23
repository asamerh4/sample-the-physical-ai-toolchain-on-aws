#!/usr/bin/env bash
# Train Isaac-Reach-UR10 for any target orientation: roll, pitch and yaw each -180..180 deg (the task itself fixes roll
# at 0 and pitch at 90 deg), the target quaternion with w >= 0, a larger network (256-128-64 instead of 64-64), and
# Isaac Sim's PhysX as in the testbed (presets=physx would pick OvPhysX, which the desktop does not have). 4,096
# arms, no window. Hydra overrides change the task without new code. The console output also goes to
# ~/pai-testbed/train-any-orientation.log.
set -euo pipefail
cd ~
mkdir -p ~/pai-testbed
isaaclab-python /opt/isaaclab/current/scripts/reinforcement_learning/train.py --rl_library rsl_rl \
  --task Isaac-Reach-UR10 --num_envs 4096 --max_iterations 2000 \
  presets=isaacsim_physx \
  "env.commands.ee_pose.ranges.roll=[-3.1416,3.1416]" \
  "env.commands.ee_pose.ranges.pitch=[-3.1416,3.1416]" \
  "env.commands.ee_pose.ranges.yaw=[-3.1416,3.1416]" \
  env.commands.ee_pose.make_quat_unique=true \
  "agent.actor.hidden_dims=[256,128,64]" "agent.critic.hidden_dims=[256,128,64]" \
  agent.run_name=any-orientation 2>&1 | tee ~/pai-testbed/train-any-orientation.log
