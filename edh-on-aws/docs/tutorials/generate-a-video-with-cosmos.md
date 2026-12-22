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

<!-- screenshot: generate-a-video-with-cosmos-side-by-side.png -->

*Screenshot to come: the reference clip of the UR3 arm on the left and the generated video on the right.*

## Change the settings

`--prompt` sets what happens in the video. It shows up in EDH's logs and in the run record, so never write
confidential text into it. `--input-clip s3://...` sets the reference clip, whose first frames set the scene. The clip
must be in the datasets scope of the job catalog, `groot-data/` by default. Without the flag, the run uses the default
clip that your administrator set. `--seed` gives another variation of the same prompt (default 100). `--steps` sets
the diffusion steps, 10 to 50 (default 35): fewer steps finish sooner, with less detail.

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
