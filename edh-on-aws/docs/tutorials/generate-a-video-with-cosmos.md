# Generate a robot video with Cosmos 3 Nano

The EDH Catalog job `cosmos3-nano-generate` makes a new robot video from a reference clip and a text prompt: 189
frames at 1280×720, about 8 seconds. NVIDIA Cosmos 3 Nano runs on one L40S-class GPU in your EKS cluster, and you
start it with your EDH sign-in. The job restores the model from a staged archive (about 17 minutes), starts the model
server inside the job (under a minute) and generates (about 11 minutes). After a 23-minute wait for a GPU, the run
took 29 minutes and cost about $3.47, estimated from On-Demand list prices.

You need:

- The `pai` CLI, signed in as in the [Quickstart](../../README.md#quickstart).
- An EKS connection for your EDH cluster, with this job turned on. That is a one-time setup for whoever runs EDH,
  described in [the Cosmos job guide](../../catalog/images/cosmos3-job/README.md).
- Optionally, AWS credentials on your computer to download the videos, and `ffmpeg` to watch them side by side.

## 1. Check that the job is ready on EKS

```bash
pai edh catalog --all
```

The line of `cosmos3-nano-generate` shows `ready` in the EKS column.

## 2. Check the plan and its cost

A dry run prints the plan and sends nothing. The prompt describes what happens in the video.

```bash
pai edh run cosmos3-nano-generate \
  --prompt "The robot arm moves smoothly over the table in bright, even studio lighting" \
  --dry-run
```

The plan names the backend, the image, your settings and the cost. The lines that matter:

```text
entry     cosmos3-nano-generate v2 (experimental) · preset default
backend   eks · <cluster> namespace edh-jobs (g6e.4xlarge)
settings  PROMPT=The robot arm moves smoothly ... SEED=100 NUM_INFERENCE_STEPS=35
runtime   max 1h (+ up to 40m start-up)
cost      $3.00/h · expected ~$3.50 (inferred) · at most ~$5.01 (1 attempt × 1h40m) · node price only
```

## 3. Generate the video

Run the same command with `--watch` instead of `--dry-run`, and answer `y` at `Submit this run?`.

```bash
pai edh run cosmos3-nano-generate \
  --prompt "The robot arm moves smoothly over the table in bright, even studio lighting" \
  --watch
```

The first line is your run id, `cosmos3-nano-generate-<yymmdd>-<hhmmss>-<4 hex>`. The run then reports its stages:
`3/7` is the model restore and `5/7` the generation. It ends with the result:

```text
<time> Pending    waiting for a GPU node
<time> Running    running                      waited 23m13s for capacity
<time>            stage 3/7 (42%)
<time>            stage 5/7 (71%)
<time> SUCCEEDED  exit 0                       ran 29m22s · ~$3.47
result   189 frames at 1280x720, 35 steps, seed 100, generated in 681 s
```

<!-- screenshot: 06-portal-eks-jobs.png -->

*Screenshot to come: the EDH portal's Amazon EKS jobs list, opened with `?namespace=edh-jobs`, showing the `cosmos3-nano-generate` job as Succeeded.*

## 4. Get the videos

1. Read the run record:

   ```bash
   pai edh runs show <run id>
   ```

2. Download the outputs. This needs AWS credentials.

   ```bash
   pai edh runs artifacts <run id> --download ./cosmos
   ```

   You get three files. `generated.mp4` is the new video, and `reference.mp4` is the clip the model got, converted to
   H.264. `result.json` holds the settings, timings and GPU memory.

3. To watch both side by side, put them into one video:

   ```bash
   ffmpeg -i cosmos/reference.mp4 -i cosmos/generated.mp4 \
     -filter_complex "[0:v]scale=-2:540,tpad=stop_mode=clone:stop_duration=10[a];[1:v]scale=-2:540[b];[a][b]hstack=shortest=1" \
     cosmos/side-by-side.mp4
   ```

![A reference clip and the generated video side by side](../images/cosmos-ur10-sim-to-scene.png)

*One frame of a side-by-side video. This run used a UR10 clip from Isaac Lab as its reference, as in
[Use your own clip](#use-your-own-clip): the reference is on the left, the generated video on the right.*

## Change the settings

`--prompt` sets what happens in the video. It shows up in EDH's logs and in the run record, so never write
confidential text into it. `--input-clip s3://...` sets the reference clip, whose first frames set the scene. The clip
must be in the datasets scope of the job catalog, `groot-data/` by default. Without the flag, the run uses the default
clip that your administrator set. [Use your own clip](#use-your-own-clip) shows how to make and upload one. `--seed`
gives another variation of the same prompt (default 100). `--steps` sets the diffusion steps, 10 to 50 (default 35):
fewer steps finish sooner, with less detail.

## Use your own clip

Any short robot video can be the reference: a camera recording, or a clip from Isaac Lab or Isaac Sim. Cosmos keeps
the arm's motion and draws the scene that the prompt describes. Two clips from the GPU desktop are in this
repository, in [`edh-on-aws/examples/cosmos-input-clips/`](../../examples/cosmos-input-clips/):

- `isaac-lab-ur10-reach.mp4`: the cloud-trained UR10 policy in Isaac Lab's Newton viewer, from
  [Play back a policy trained in the cloud](desktop-train-and-watch.md#play-back-a-policy-trained-in-the-cloud).
- `isaac-sim-testbed-ur10.mp4`: the same policy in Isaac Sim, from
  [Test a trained policy in Isaac Sim](test-a-policy-in-isaac-sim.md).

1. Make the clip match what the job generates: 1280×720 at 24 frames per second, 8 seconds (192 frames). From a
   screen recording, cut 8 seconds, crop the 3D view, scale it, and drop the sound and the recording's metadata.
   `crop` takes the width, the height and the top-left corner of the 3D view in pixels. Keep the crop at 16:9, or
   the picture gets stretched.

   ```bash
   ffmpeg -ss 6 -t 8 -i recording.mov \
     -vf "crop=<width>:<height>:<x>:<y>,scale=1280:720,fps=24" \
     -c:v libx264 -pix_fmt yuv420p -an -map_metadata -1 my-clip.mp4
   ```

2. Upload it into the datasets scope of the job catalog, `groot-data/` by default, under a new name. This needs AWS
   credentials that may write to that bucket, which whoever runs EDH set up.

   ```bash
   aws s3 cp my-clip.mp4 s3://<datasets bucket>/groot-data/<your folder>/episode_000000.mp4
   ```

3. Generate. The prompt describes the new scene, and the label finds the run again in `pai edh runs list`.

   ```bash
   pai edh run cosmos3-nano-generate \
     --input-clip s3://<datasets bucket>/groot-data/<your folder>/episode_000000.mp4 \
     --prompt "A real UR10 industrial robot arm mounted on a steel workbench in a bright, modern factory hall, warm afternoon sunlight through tall windows, polished concrete floor, realistic metal and plastic materials, photorealistic, steady camera" \
     --label "UR10 sim, new scenery" --watch
   ```

   The plan warns that the CLI cannot see the datasets bucket. That is expected: the job's role checks that the clip
   is in the datasets scope.

With the Isaac Lab clip and this prompt, the run on 2026-12-23 waited 4 minutes for a GPU and generated 189 frames
at 1280×720 in 681 s. The whole job took about 25 minutes.

![The Isaac Lab clip on the left and the video that Cosmos made of it on the right](../images/cosmos-ur10-sim-to-scene.gif)

*Left: the UR10 in Isaac Lab's Newton viewer. Right: Cosmos 3 Nano turned it into a factory hall, with the same
motion.*

The clip from the Isaac Sim testbed ran the same way, with another scene in the prompt:

```bash
pai edh run cosmos3-nano-generate \
  --input-clip s3://<datasets bucket>/groot-data/<your folder>/episode_000000.mp4 \
  --prompt "A UR10 robot arm moves its tool between points above a wooden workbench in a bright university robotics lab: white walls, large windows with soft daylight, shelves with tools and cables, a whiteboard in the background. Realistic materials, steady camera." \
  --label "UR10 Isaac Sim testbed, lab scene" --watch
```

It generated 189 frames at 1280×720 in 651 s. The whole job took about 31 minutes, because the model restore took
longer this time (19 minutes).

![The Isaac Sim clip on the left and the robotics lab that Cosmos made of it on the right](../images/cosmos-isaac-sim-to-lab.gif)

*Left: the UR10 in the Isaac Sim testbed. Right: the same motion in a university robotics lab.*

## Make a clip in minutes on a running server

Each run of this job loads the model from scratch. For live demos, whoever runs the cluster can keep the PAI
Toolchain's Cosmos server running and reach it from their computer, as described in
[Keep a Cosmos server running for live demos](../run-on-eks.md#keep-a-cosmos-server-running-for-live-demos).

## If something goes wrong

- `cosmos3-nano-generate is not ready on any backend`: the job is off, or your settings know no EKS connection. Run
  `pai edh init --refresh` with AWS credentials, or ask whoever runs EDH.
- `needs --input-clip`: no default clip is set for your deployment. Pass `--input-clip`.
- `Pending  waiting for a GPU node` for a long time: no L40S-class GPU is free in the Region. The job waits up to its
  start-up allowance of 40 minutes. Whoever runs EDH can hold capacity with a capacity reservation, as in
  [Hold GPU capacity](../run-on-eks.md#hold-gpu-capacity-optional).
- The run fails with an exit code from 20 to 35: the code names the step. See the table in
  [the Cosmos job guide](../../catalog/images/cosmos3-job/README.md#if-something-goes-wrong).

More fixes are in [Fix a problem](../troubleshooting.md).
