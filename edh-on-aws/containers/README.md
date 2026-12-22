# PAI containers on EDH desktops

Status (2026-12-21): [not tested live](../README.md#validation-status). The `pai edh container` commands have no live
run yet. The containers stage of `pai edh desktop install` is tested live: it installs rootless Podman and the NVIDIA
Container Toolkit.

> **Optional.** You do not need containers to start. For interactive work, use the desktop's own Isaac Sim and
> Isaac Lab from `pai edh desktop install` ([Get a GPU desktop](../docs/gpu-desktop.md)).

What you get: the PAI (Physical AI Toolchain) training images that your cloud jobs start from, on your EDH desktop's
GPU. Each one, such as `isaac-lab` or `gr00t-training`, is 16 to 30 GB, so the first pull needs that much free disk.

The images come from Amazon ECR (Elastic Container Registry). They run with rootless Podman, which runs containers as
your own user, without root. Docker is the fallback when Podman is missing, or when `PAI_CONTAINER_RUNTIME=docker` is
set. The GPUs reach a container through CDI (Container Device Interface), a file that describes them to Podman.

Two other features use the same setup. Neither is tested live:

- The install's `isaaclab-image` add-on pulls one Isaac Lab image, chosen in your desktop-software settings, during
  the install (`--addons isaaclab-image`).
- `pai edh run <entry> --local` runs a catalog job on the desktop's GPU
  ([run on your desktop's GPU](../docs/training-jobs.md#run-on-your-desktops-gpu-not-tested-live)).

## Use

Before you start:

- Your desktop has the PAI install ([Install the PAI software](../docs/gpu-desktop.md#install-the-pai-software)).
  Its containers stage sets up Podman and the GPUs.
- You can pull PAI's images, with your own AWS sign-in on the desktop or with the desktop's shared role
  ([AWS access](#aws-access)).

Run the commands in a terminal on the desktop, where the GPU is. The install put `pai` there. The commands use AWS,
not your EDH sign-in.

1. Check the desktop's container setup.

   ```bash
   pai edh container check    # not tested live
   ```

   It prints one line per check (`PASS`, `WARN`, `FAIL` or `SKIP`) and exits 9 when a check fails.

2. Pull an image, with a tag that exists. With your own AWS sign-in,
   `aws ecr list-images --repository-name physical-ai/isaac-lab` lists the tags. PAI's pull policy does not allow
   listing.

   ```bash
   pai edh container pull isaac-lab:latest    # not tested live
   ```

   It looks up the tag's digest in ECR and pulls exactly that digest. It prints `pulled:` and the digest, or
   `present:` when the desktop already has the image.

3. Run a command with the GPUs. Put the command after `--`, so that its options are not read as options of `run`.

   ```bash
   pai edh container run isaac-lab -- nvidia-smi -L    # not tested live
   ```

   It lists the desktop's GPUs from inside the container, and exits with the container's exit code.

4. Run your own code on your own data. This example passes a Hugging Face token, so export `HF_TOKEN` in your shell
   first. Replace `python train.py` with your command.

   ```bash
   pai edh container run isaac-lab -v ~/work:/workspace/work -e HF_TOKEN -- python train.py    # not tested live
   ```

   `-v` mounts your folder. `-e HF_TOKEN` passes your token by name, so its value never appears on a command line.

| Option of `run` | What it does |
|---|---|
| `-e NAME` | Passes a variable by name, for secrets. `-e NAME=VALUE` is for plain values and refuses anything secret-like. |
| `-v SRC:DST` | Mounts your own data or code. System folders such as `/etc`, `/run` and `/var` are refused. |
| `-w DIR` | Sets the working directory inside the container, an absolute path |
| `--gpu auto`, `on` or `off` | Passes the GPUs when CDI lists them (the default), always (fails without them), or never |
| `--gui` | Shows windows on the desktop's display, for your own user only |
| `--pull` | Pulls the image first when the desktop does not have it |
| `--dry-run` | Prints the runtime command and runs nothing |

`pai edh container list` lists the PAI images on the desktop. `pai edh container login` signs Podman in to the PAI
registry for 12 hours; the commands above do not need it.

## What the desktop needs

The PAI install sets up everything in this table, in its `containers` and `owner` stages. Run it from your computer:

```bash
pai edh desktop install <desktop>                       # tested live: every stage, containers included
pai edh desktop install <desktop> --stages containers   # not tested live: only this stage
```

| Need | What the install does |
|---|---|
| Podman and the NVIDIA Container Toolkit | Installs Ubuntu's `podman`, `uidmap` and `slirp4netns`, and a pinned toolkit from NVIDIA's signed repository |
| CDI for the GPUs | The toolkit's `nvidia-cdi-refresh` units write `/var/run/cdi/nvidia.yaml` at boot and after a driver change |
| Storage on local disk, not on the shared home folder | Puts the desktop owner's container storage in `/var/cache/pai/<owner>/containers/storage` |
| User namespaces | Gives the desktop owner one range of subordinate IDs in `/etc/subuid` and `/etc/subgid` |

`pai edh container check` shows what is still missing. EDH installs and pins the NVIDIA driver: never install or
replace it for containers.

<details><summary>Set up a desktop by hand, without the PAI install (not tested live)</summary>

Do this once, as root:

1. **Packages.** Install Podman, `uidmap` and NVIDIA's `nvidia-container-toolkit`.
2. **CDI.** Generate the specification at every boot, after EDH's bootstrap has installed the driver:
   `nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml`, for example from a oneshot systemd unit.
3. **Storage on local disk.** Rootless storage does not work on the shared home's network file system. Set
   `rootless_storage_path` in `/etc/containers/storage.conf` to a local folder, such as
   `/var/tmp/containers-$USER/storage`.
4. **User namespaces.** Add subordinate ID ranges to `/etc/subuid` and `/etc/subgid`. Without them, set
   `ignore_chown_errors = "true"` in `/etc/containers/storage.conf`.

</details>

## AWS access

`pull` and `login` use your own AWS sign-in on the desktop when you have one, for example after `aws sso login`.
Otherwise they use EDH's desktop role, the machine role that every desktop of the cluster shares. The
`isaaclab-image` add-on always uses that role.

The desktop role can pull only after the setup attaches PAI's ECR pull policy to it. The policy allows
`ecr:GetAuthorizationToken` and the three pull actions on `repository/<prefix>/*`: no push, delete or listing.
`pai edh container policy --region <region>` prints it for review.

> **Warning:** Once PAI's ECR pull policy is on EDH's desktop role, every EDH user of the cluster can pull PAI's
> images on their desktop (read only).

To let the desktop role pull:

1. In `edh-on-aws/infra`, set `enable_desktop_containers = true` and apply. Also set
   `desktop_ecr_repository_prefix` when your repositories are not under the PAI `project_name` (default
   `physical-ai`).
2. Attach the policy with runbook step OP-I3: copy the new inputs file into `edh-on-aws/operator` and apply there
   ([how](../operator/README.md#use)).

The live test ran both steps during the setup, but no image has been pulled with the role yet. PAI's code never
attaches anything to EDH's roles.

## Security notes

- The ECR password never appears on a command line, in output or in a log. After `login`, Podman keeps the login in
  `$XDG_RUNTIME_DIR/containers/auth.json`, which is in memory and gone at sign-out. Docker keeps it in
  `~/.docker/config.json` on the shared home folder, unless a credential helper is configured.
- No port is ever published, and `--privileged` is never used. With `--network host`, which you must ask for, the
  desktop's security group decides who can reach a server in the container.
- Your EDH token never reaches a container. AWS credential variables reach it only when you pass them by name.
- Only PAI's repositories are used (`physical-ai/*`, or `--repository-prefix`). Other registries are refused.
- Docker's daemon normally runs as root, so membership in the `docker` group means root on the desktop. That is why
  rootless Podman is the default.

## If something goes wrong

| You see | What to do |
|---|---|
| `error: neither podman nor docker is installed on this machine` | Run `pai edh desktop install <desktop>` from your computer. Its containers stage installs Podman. |
| `error: ECR sign-in: access denied by IAM` | The AWS identity in use may not pull PAI's images. Sign in with your own, or attach the ECR pull policy. |
| `error: physical-ai/isaac-lab:latest is not in ECR`, with a reason in parentheses | The tag does not exist. With your own AWS sign-in, list the tags: `aws ecr list-images --repository-name physical-ai/isaac-lab`. |
| `error: isaac-lab:latest is not on this desktop (podman)` | Pull it first with `pai edh container pull`, or add `--pull` to `run`. |
| `warning: the GPUs are not passed: no CDI specification provides nvidia.com/gpu=all` | Run `pai edh container check` and follow the hint on its `cdi` line. |

More fixes: [desktop and desktop-software problems](../docs/troubleshooting.md#desktop-and-desktop-software-problems).

## Next

- [Get a GPU desktop with Isaac Sim and Isaac Lab](../docs/gpu-desktop.md)
- [PAI desktop software: the install's stages](../desktop/README.md#setup-stages)
- [Train through EDH](../docs/training-jobs.md)
