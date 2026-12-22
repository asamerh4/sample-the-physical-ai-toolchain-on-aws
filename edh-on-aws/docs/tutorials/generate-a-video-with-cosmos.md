# Generate a robot video with Cosmos 3 Nano

Status (2026-12-22): [tested live](../../README.md#validation-status) once on Amazon EKS.

## What you get

A new robot video from a reference clip and a text prompt: 189 frames at 1280×720, about 8 seconds. NVIDIA Cosmos 3
Nano makes it on one L40S-class GPU in your EKS cluster, and you start it with your EDH sign-in. In the live test the
run took 29 minutes after a 23-minute wait for a GPU, and cost about $3.47.

The job is the catalog entry `cosmos3-nano-generate`. It restores the model from a staged archive (about 17
minutes), starts the model server inside the job (under a minute) and generates (about 11 minutes). Prices are
estimates from On-Demand list prices.

## Before you start

- You can sign in to EDH: see [Start here](../../README.md#start-here) in the README.
- Your EDH cluster has an EKS connection, and the entry is turned on. That is a one-time setup for whoever runs EDH:
  [the Cosmos job guide](../../catalog/images/cosmos3-job/README.md).
- Optional: AWS credentials on your computer, to download the videos.

## Generate a video

1. Check that the entry is ready on EKS.

   ```bash
   pai edh catalog --all   # tested live
   ```

   The line of `cosmos3-nano-generate` shows `ready` in the EKS column.

2. Preview the run. A dry run sends nothing.

   ```bash
   pai edh run cosmos3-nano-generate --prompt "The robot arm moves smoothly over the table in bright, even studio lighting" --dry-run   # tested live
   ```

   The plan names the backend, the image, your settings and the cost (abridged):

   ```text
   entry     cosmos3-nano-generate v2 (experimental) · preset default
   backend   eks · <cluster> namespace edh-jobs (g6e.4xlarge)
   settings  PROMPT=The robot arm moves smoothly ... SEED=100 NUM_INFERENCE_STEPS=35
   runtime   max 1h (+ up to 40m start-up)
   cost      $3.00/h · expected ~$3.50 (inferred) · at most ~$5.01 (1 attempt × 1h40m) · node price only
   ```

3. Run it and follow it to the end.

   ```bash
   pai edh run cosmos3-nano-generate --prompt "The robot arm moves smoothly over the table in bright, even studio lighting" --watch   # tested live
   ```

   Answer `y` at `Submit this run?`. The first line is your run id. The live test printed:

   ```text
   cosmos3-nano-generate-<yymmdd>-<hhmmss>-<4 hex>
   <time> Pending    waiting for a GPU node
   <time> Running    running                      waited 23m13s for capacity
   <time>            stage 3/7 (42%)
   <time>            stage 5/7 (71%)
   <time> SUCCEEDED  exit 0                       ran 29m22s · ~$3.47
   result   189 frames at 1280x720, 35 steps, seed 100, generated in 681 s
   ```

   The `3/7` line is the model restore, the `5/7` line the generation.

   <!-- screenshot: 06-portal-eks-jobs.png -->
   > **Screenshot to come:** the EDH portal's Amazon EKS jobs list, opened with `?namespace=edh-jobs`, showing the
   > `cosmos3-nano-generate` job as Succeeded.

4. Get the videos.

   ```bash
   pai edh runs show <run id>                          # tested live
   pai edh runs artifacts <run id> --download ./cosmos  # tested live, needs AWS credentials
   ```

   You get `generated.mp4` (the new video), `reference.mp4` (the clip the model got, converted to H.264) and
   `result.json` (settings, timings and GPU memory). To watch both side by side:

   ```bash
   ffmpeg -i cosmos/reference.mp4 -i cosmos/generated.mp4 -filter_complex \
     "[0:v]scale=-2:540,tpad=stop_mode=clone:stop_duration=10[a];[1:v]scale=-2:540[b];[a][b]hstack=shortest=1" \
     cosmos/side-by-side.mp4
   ```

   <!-- screenshot: generate-a-video-with-cosmos-side-by-side.png -->
   > **Screenshot to come:** the reference clip of the UR3 arm on the left and the generated video on the right.

## Change the job

| Flag | What it changes |
|---|---|
| `--prompt` | What happens in the video. The prompt shows up in EDH's logs and in the run record: never write confidential text |
| `--input-clip s3://...` | The reference clip: its first frames set the scene. It must be in the catalog's datasets scope (`groot-data/` by default). Without the flag, the run uses the default clip your admin set |
| `--seed` | Another variation of the same prompt (default 100) |
| `--steps` | Diffusion steps, 10 to 50 (default 35). Fewer steps finish sooner, with less detail |

## Make a clip in minutes on a running server

Each catalog job loads the model from scratch. For live demos, whoever runs the cluster can keep PAI's Cosmos server
running and reach it from their computer:
[Keep a Cosmos server running for live demos](../run-on-eks.md#keep-a-cosmos-server-running-for-live-demos).

## If something goes wrong

| What you see | What to do |
|---|---|
| `cosmos3-nano-generate is not ready on any backend` | The entry is off, or your settings know no EKS connection: run `pai edh init --refresh` with AWS credentials, or ask whoever runs EDH |
| `needs --input-clip` | No default clip is set for your deployment: pass `--input-clip` |
| `Pending  waiting for a GPU node` for a long time | No L40S-class GPU is free in the Region. The job waits up to its start-up allowance (40 minutes). Whoever runs EDH can hold capacity with a capacity reservation ([run-on-eks.md](../run-on-eks.md#hold-gpu-capacity-optional)) |
| The run fails with an exit code from 20 to 35 | The code names the step: see the table in [the Cosmos job guide](../../catalog/images/cosmos3-job/README.md#if-something-goes-wrong) |

More: [Fix a problem](../troubleshooting.md).

## Next

- [Run jobs on your EKS cluster](../run-on-eks.md)
- [All tutorials](README.md)
