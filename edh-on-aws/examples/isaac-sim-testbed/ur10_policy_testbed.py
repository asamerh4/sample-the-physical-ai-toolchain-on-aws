"""Isaac Sim testbed: a UR10 reach policy trained with Isaac Lab drives a UR10 in Isaac Sim (PhysX).

    /opt/isaacsim/current/python.sh ur10_policy_testbed.py --policy <run>/exported/policy.pt [--targets 20] [--headless]

The policy is the TorchScript actor that Isaac Lab's play.py exports (exported/policy.pt). The testbed rebuilds the
task's interface from its params/env.yaml (Isaac-Reach-UR10): 25 observations (joint positions relative to the start
pose, joint velocities, the target pose of ee_link in the base frame as position and x-y-z-w quaternion, the last
action), 6 actions (joint position targets = start pose + 0.5 x action), physics at 1/60 s and the policy every second
step (30 Hz), joint drives with stiffness 800 and damping 40. Every 4 s it moves the target frame to a new random pose
and prints how close the end effector got.

Quaternions: Isaac Lab 3 writes them x-y-z-w (its observations, quat_from_euler_xyz); the Isaac Sim prim API used here
takes and returns w-x-y-z. The policy gets x-y-z-w; a check at start-up confirms the Isaac Sim order.

--orientation task  roll 0, pitch 90 deg, yaw -180..180 deg: the range Isaac-Reach-UR10 trains on (tool points down)
--orientation any   roll, pitch and yaw each -180..180 deg: needs a policy trained on that range with
                    make_quat_unique=true (see train-any-orientation.sh); the policy gets the quaternion with w >= 0
"""
import argparse
import math
import random
import time

parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument("--policy", required=True, help="exported/policy.pt of an Isaac-Reach-UR10 run")
parser.add_argument("--targets", type=int, default=0, help="stop after this many targets (0: run until closed)")
parser.add_argument("--headless", action="store_true")
parser.add_argument("--seed", type=int, default=7)
parser.add_argument("--fast", action="store_true", help="run as fast as the GPU allows instead of in real time")
parser.add_argument("--smooth", type=float, default=1.0,
                    help="low-pass filter on the actions: 1.0 = off, 0.3 = strong (exponential moving average)")
parser.add_argument("--orientation", choices=["task", "any"], default="task",
                    help="target orientations: the task's range (tool down, any yaw) or any orientation")
args = parser.parse_args()

from isaacsim import SimulationApp  # noqa: E402

app = SimulationApp({"headless": args.headless, "width": 1600, "height": 900})

import numpy as np  # noqa: E402
import torch  # noqa: E402
from isaacsim.core.api import World  # noqa: E402
from isaacsim.core.prims import SingleArticulation, SingleXFormPrim  # noqa: E402
from isaacsim.core.utils.stage import add_reference_to_stage  # noqa: E402
from isaacsim.core.utils.types import ArticulationAction  # noqa: E402
from isaacsim.core.utils.viewports import set_camera_view  # noqa: E402
import omni.usd  # noqa: E402
from pxr import PhysxSchema, Usd, UsdPhysics  # noqa: E402

UR10_USD = ("https://omniverse-content-production.s3-us-west-2.amazonaws.com/Assets/Isaac/6.0/Isaac/IsaacLab/Robots/"
            "UniversalRobots/UR10/ur10_instanceable.usd")
START = np.array([0.0, -1.712, 1.712, 0.0, 0.0, 0.0])
SCALE, STIFFNESS, DAMPING, EFFORT, MAX_VEL = 0.5, 800.0, 40.0, 87.0, 100.0  # Isaac Lab: N m/rad, N m s/rad, N m, rad/s
JOINTS = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]
RANGES = {"x": (0.35, 0.65), "y": (-0.2, 0.2), "z": (0.15, 0.5), "yaw": (-3.14, 3.14)}
FULL_TURN = (-math.pi, math.pi)
PHYSICS_DT, DECIMATION, TARGET_SECONDS = 1.0 / 60.0, 2, 4.0


def quat_from_euler_xyz(roll: float, pitch: float, yaw: float) -> np.ndarray:
    """Isaac Lab's roll-pitch-yaw formula, returned w-x-y-z for the Isaac Sim prim API."""
    cy, sy = math.cos(yaw * 0.5), math.sin(yaw * 0.5)
    cr, sr = math.cos(roll * 0.5), math.sin(roll * 0.5)
    cp, sp = math.cos(pitch * 0.5), math.sin(pitch * 0.5)
    return np.array([cy * cr * cp + sy * sr * sp, cy * sr * cp - sy * cr * sp,
                     cy * cr * sp + sy * sr * cp, sy * cr * cp - cy * sr * sp])


def angle_between(q1: np.ndarray, q2: np.ndarray) -> float:
    return 2.0 * math.acos(min(1.0, abs(float(np.dot(q1, q2)))))


rng = random.Random(args.seed)


def new_target():
    pos = np.array([rng.uniform(*RANGES["x"]), rng.uniform(*RANGES["y"]), rng.uniform(*RANGES["z"])])
    if args.orientation == "any":
        return pos, quat_from_euler_xyz(rng.uniform(*FULL_TURN), rng.uniform(*FULL_TURN), rng.uniform(*FULL_TURN))
    return pos, quat_from_euler_xyz(0.0, math.pi / 2.0, rng.uniform(*RANGES["yaw"]))


def policy_quat(q_wxyz: np.ndarray) -> np.ndarray:
    """The target orientation as the policy saw it in training: x-y-z-w, with w >= 0 for --orientation any."""
    q = np.array([q_wxyz[1], q_wxyz[2], q_wxyz[3], q_wxyz[0]])
    return -q if args.orientation == "any" and q[3] < 0 else q


world = World(physics_dt=PHYSICS_DT, rendering_dt=PHYSICS_DT, stage_units_in_meters=1.0)
world.scene.add_default_ground_plane(z_position=-0.01)
add_reference_to_stage(UR10_USD, "/World/UR10")
robot = world.scene.add(SingleArticulation("/World/UR10", name="ur10"))
# The target as a coordinate frame (x red, y green, z blue), so its yaw is visible; a cube looks the same when turned.
from pxr import Gf, UsdGeom  # noqa: E402
_stage = omni.usd.get_context().get_stage()
UsdGeom.Xform.Define(_stage, "/World/Target")
for axis, color, offset in (("x", (1.0, 0.1, 0.05), (0.06, 0, 0)), ("y", (0.1, 0.8, 0.1), (0, 0.06, 0)), ("z", (0.1, 0.3, 1.0), (0, 0, 0.06))):
    cube = UsdGeom.Cube.Define(_stage, f"/World/Target/{axis}")
    cube.GetSizeAttr().Set(1.0)
    xf = UsdGeom.XformCommonAPI(cube)
    xf.SetTranslate(Gf.Vec3d(*offset))
    xf.SetScale(Gf.Vec3f(0.12 if axis == "x" else 0.012, 0.12 if axis == "y" else 0.012, 0.12 if axis == "z" else 0.012))
    cube.GetDisplayColorAttr().Set([Gf.Vec3f(*color)])
target = SingleXFormPrim("/World/Target", name="target")
ee = SingleXFormPrim("/World/UR10/ee_link")

# The training's joint drives, written to USD: angular drives take degrees there, Isaac Lab's values are per radian.
stage = omni.usd.get_context().get_stage()
per_deg = math.pi / 180.0
found = []
for prim in Usd.PrimRange(stage.GetPrimAtPath("/World/UR10"), Usd.TraverseInstanceProxies()):
    if prim.GetName() in JOINTS and prim.IsA(UsdPhysics.RevoluteJoint):
        before = UsdPhysics.DriveAPI(prim, "angular").GetStiffnessAttr().Get() if prim.HasAPI(UsdPhysics.DriveAPI) else None
        found.append((prim.GetName(), before))
print(f"[testbed] USD drive stiffness before (N m/deg): {found}", flush=True)
set_camera_view(eye=np.array([1.75, 1.35, 1.15]), target=np.array([0.35, 0.0, 0.3]))

# Check the quaternion order of the Isaac Sim prim API: a 90 deg turn about z must point the frame's x axis along +y.
target.set_world_pose(position=np.array([0.5, 0.0, 0.3]), orientation=np.array([math.cos(math.pi / 4), 0, 0, math.sin(math.pi / 4)]))
x_axis = UsdGeom.Xformable(_stage.GetPrimAtPath("/World/Target")).ComputeLocalToWorldTransform(Usd.TimeCode.Default()).TransformDir(Gf.Vec3d(1, 0, 0))
print(f"[testbed] check: Isaac Sim prim API takes w-x-y-z: {abs(x_axis[1] - 1.0) < 1e-3} (x axis {tuple(round(v, 3) for v in x_axis)})", flush=True)

world.reset()
robot.set_joint_positions(START)
controller = robot.get_articulation_controller()
view = robot._articulation_view
print(f"[testbed] PhysX gains before: kp {np.round(view.get_gains()[0], 2).tolist()} kd {np.round(view.get_gains()[1], 2).tolist()}", flush=True)
view.set_gains(kps=np.full((1, 6), STIFFNESS), kds=np.full((1, 6), DAMPING))  # PhysX tensor API: per radian
view.set_max_efforts(np.full((1, 6), EFFORT))
view.set_max_joint_velocities(np.full((1, 6), MAX_VEL))
kp, kd = view.get_gains()
print(f"[testbed] PhysX gains now: kp {np.round(kp, 2).tolist()} kd {np.round(kd, 2).tolist()} (per radian, as in training)", flush=True)
policy = torch.jit.load(args.policy, map_location="cpu").eval()
print(f"[testbed] policy {args.policy} | joints {robot.dof_names} | orientation {args.orientation}", flush=True)

pos, quat = new_target()
target.set_world_pose(position=pos, orientation=quat)
last = np.zeros(6, dtype=np.float32)
steps_per_target = int(TARGET_SECONDS / (PHYSICS_DT * DECIMATION))
step, policy_steps, done, errors = 0, 0, 0, []
window_q, window_a = [], []
clock = time.perf_counter()
while app.is_running():
    world.step(render=not args.headless)
    if not args.fast:  # real time: one physics step per 1/60 s of wall time, as a real arm would move
        clock += PHYSICS_DT
        time.sleep(max(0.0, clock - time.perf_counter()))
    if not world.is_playing():
        continue
    step += 1
    if step % DECIMATION:
        continue
    q, qd = robot.get_joint_positions(), robot.get_joint_velocities()
    obs = np.concatenate([q - START, qd, pos, policy_quat(quat), last]).astype(np.float32)
    with torch.no_grad():
        action = policy(torch.from_numpy(obs).unsqueeze(0)).squeeze(0).numpy()
    last = action.astype(np.float32)
    window_q.append(q.copy()); window_a.append(np.abs(action))
    smoothed = action if policy_steps == 0 or args.smooth >= 1.0 else args.smooth * action + (1.0 - args.smooth) * smoothed
    robot.apply_action(ArticulationAction(joint_positions=START + SCALE * smoothed))
    policy_steps += 1
    if policy_steps % steps_per_target == 0:
        ee_pos, ee_quat = ee.get_world_pose()
        err_cm, err_deg = 100.0 * float(np.linalg.norm(ee_pos - pos)), math.degrees(angle_between(ee_quat, quat))
        errors.append((err_cm, err_deg))
        done += 1
        print(f"[testbed] target {done}: end effector {err_cm:.1f} cm and {err_deg:.0f} deg from the target", flush=True)
        wq, wa = np.array(window_q), np.array(window_a)
        print("[testbed]   joint motion (deg): " + " ".join(f"{n.replace('_joint', '')}={math.degrees(r):.0f}" for n, r in zip(JOINTS, wq.max(0) - wq.min(0)))
              + " | mean |action|: " + " ".join(f"{v:.2f}" for v in wa.mean(0)), flush=True)
        window_q, window_a = [], []
        if args.targets and done >= args.targets:
            break
        pos, quat = new_target()
        target.set_world_pose(position=pos, orientation=quat)

if errors:
    cm = [e[0] for e in errors]
    deg = [e[1] for e in errors]
    print(f"[testbed] {len(errors)} targets: mean {np.mean(cm):.1f} cm, worst {max(cm):.1f} cm, "
          f"within 5 cm {sum(c <= 5.0 for c in cm)}/{len(cm)} | orientation mean {np.mean(deg):.0f} deg, "
          f"within 15 deg {sum(d <= 15.0 for d in deg)}/{len(deg)}", flush=True)
app.close()
