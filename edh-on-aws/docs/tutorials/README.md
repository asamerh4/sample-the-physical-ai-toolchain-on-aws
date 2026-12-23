# Tutorials

Each tutorial runs one EDH Catalog job, a ready-made job that you start with `pai edh run`, from the first command to
its result. Your EDH sign-in is enough to run and follow every job. AWS credentials on your computer add the `result`
lines, the logs and the output files, and the desktop tutorial needs an AWS identity that may install the PAI
Toolchain's desktop software. Times and costs come from measured runs, and the wait for a GPU varies. Costs are
estimates from On-Demand list prices, before discounts, storage and data transfer.

Work through them in this order. The first one proves the whole path.

1. [Run your first GPU job](first-gpu-job.md) runs `gpu-check` on AWS Batch or Amazon EKS, from your EDH sign-in to a
   cloud GPU, for less than $1. It also runs `gpu-check-gr00t`, the same check on the GR00T compute.
2. [Train a G1 humanoid robot to walk](train-g1-walking.md) trains a walking policy with `isaac-lab-ppo`. The smoke
   run trains for 47 s for about $0.79, the full run for 33 minutes for about $2.41.
3. [Score your G1 walking policy in Isaac Lab Arena](score-g1-in-arena.md) scores that policy with
   `arena-g1-velocity-eval` in 2 min 49 s for about $0.57, and checks with `arena-smoke` that Isaac Sim renders on a
   cloud GPU, for about $1.21. Its pipeline `g1-velocity-train-eval`, which trains and scores in one command, has not
   run live yet.
4. [Train a UR10 robot arm to reach targets](train-ur10-reach.md) runs `isaac-lab-ppo` with
   `--task Isaac-Reach-UR10-v0` in 9 min 26 s for about $0.85, then saves it as your team's own EDH Catalog job,
   `isaac-lab-ppo-ur10-reach`.
5. [Train robot arms on your GPU desktop and watch them learn](desktop-train-and-watch.md) trains Franka arms in Isaac
   Lab on your EDH desktop, live in a window. It has no job cost: you pay the desktop's hourly price. It also trains
   UR10 arms, shows why a short training shakes, and plays the cloud-trained UR10 policy back.
6. [Test a trained policy in Isaac Sim](test-a-policy-in-isaac-sim.md) runs that UR10 policy in an Isaac Sim scene on
   the desktop, outside Isaac Lab, and prints how close the arm gets to each target.

Two more walkthroughs cover other components. [Generate a robot video with Cosmos](generate-a-video-with-cosmos.md)
makes a video from a clip and a prompt with `cosmos3-nano-generate`, in 29 minutes after a 23-minute wait for a GPU,
for about $3.47, and shows how to use your own clip, for example from Isaac Lab. <!-- cosmos-status --> It runs on Amazon EKS only, with no AWS Batch backend, and its overlay example
`cosmos3-super-generate` has not run live. The [GR00T example on UR3 data](../example-ur3-arm.md) fine-tunes GR00T
N1.7 on UR3 arm demonstrations with `gr00t-n17-finetune`. Only its 15-step smoke run has run live, in about 17 minutes
end to end.

A few EDH Catalog jobs have no tutorial yet and are off by default. `gr00t-n17-finetune-4gpu` needs GR00T compute
with 4 or more GPUs per instance, and `gr00t-n16-finetune` needs the N1.6 image under a unique `n16-<commit>` tag.
Neither has run live. `arena-g1-dex3-eval` is not available yet, because its image needs a change to its evaluation
script, and the pipeline `gr00t-n17-g1-train-eval` waits for it. For a team's own job, the overlay example
`isaac-lab-ppo-anymal` in [Team overlays](../../catalog/README.md#extends-and-team-overlays) is a starting point. It
has not run live.
