# Containers on EDH desktops

The `pai edh container` commands run the PAI Toolchain's training images, the same images that cloud jobs start
from, on the GPU of your EDH desktop. You do not need them to start: the desktop install already brings Isaac Sim and
Isaac Lab ([GPU desktops](../docs/gpu-desktop.md)). These commands have not run live yet.

The images come from Amazon ECR and run with rootless Podman. Docker is the fallback when Podman is missing, or when
`PAI_CONTAINER_RUNTIME=docker` is set. The GPUs reach a container through CDI. Each image, such as `isaac-lab` or
`gr00t-training`, is 16 to 30 GB, so the first pull needs that much free disk.

Two other features build on the same setup, and neither has run live yet. The install's `isaaclab-image` add-on
(`--addons isaaclab-image`) pulls one Isaac Lab image during the install, chosen in your desktop-software settings.
`pai edh run <entry> --local` runs an EDH Catalog job on the desktop's GPU, as described in
[run on your desktop's GPU](../docs/training-jobs.md#run-on-your-desktops-gpu).

## Run an image on your desktop

Prerequisites:

- The desktop has the software from `pai edh desktop install`
  ([install the software](../docs/gpu-desktop.md#2-install-the-desktop-software)). Its containers stage sets up Podman and
  the GPUs.
- An AWS identity that may pull the images: your own AWS sign-in on the desktop, or the desktop's shared role
  ([AWS access](#aws-access)).

Run the commands in a terminal on the desktop, where the GPU is. The install put `pai` there. These commands use AWS,
not your EDH sign-in.

### 1. Check the desktop's container setup

This shows whether the desktop is ready for containers, and what is still missing if it is not.

```bash
pai edh container check
```

It prints one line per check, `PASS`, `WARN`, `FAIL` or `SKIP`, and exits 9 when a check fails.

### 2. Pull an image

The pull needs a tag that exists. List the tags with your own AWS sign-in, because the PAI Toolchain's pull policy
does not allow listing:

```bash
aws ecr list-images --repository-name physical-ai/isaac-lab
```

Then pull the image. The command looks up the tag's digest in ECR and pulls exactly that digest.

```bash
pai edh container pull isaac-lab:latest
```

It prints `pulled:` and the digest, or `present:` when the desktop already has the image.

### 3. Run a command with the GPUs

Put the command after `--`, so that its options are not read as options of `run`. This one lists the desktop's GPUs
from inside the container:

```bash
pai edh container run isaac-lab -- nvidia-smi -L
```

`run` exits with the container's exit code.

### 4. Run your own code on your own data

`-v` mounts your folder. `-e HF_TOKEN` passes your Hugging Face token by name, so its value never appears on a
command line. Export `HF_TOKEN` in your shell first, and replace `python train.py` with your command:

```bash
pai edh container run isaac-lab \
  -v ~/work:/workspace/work \
  -e HF_TOKEN \
  -- python train.py
```

The options of `run`:

- `-e NAME` passes a variable by name, for secrets. `-e NAME=VALUE` is for plain values and refuses anything
  secret-like.
- `-v SRC:DST` mounts your own data or code. System folders such as `/etc`, `/run` and `/var` are refused.
- `-w DIR` sets the working directory inside the container, an absolute path.
- `--gpu auto`, the default, passes the GPUs when CDI lists them. `--gpu on` always passes them and fails without
  them, and `--gpu off` never passes them.
- `--gui` shows windows on the desktop's display, for your own user only.
- `--pull` pulls the image first when the desktop does not have it.
- `--dry-run` prints the runtime command and runs nothing.

`pai edh container list` lists the PAI Toolchain's images on the desktop. `pai edh container login` signs Podman in
to the registry for 12 hours. The commands above do not need it.

## What the desktop needs

`pai edh desktop install` sets up all of this in its `containers` and `owner` stages
([the install's stages](../desktop/README.md#setup-stages)):

- Podman and the NVIDIA Container Toolkit: Ubuntu's `podman`, `uidmap` and `slirp4netns`, and a pinned toolkit from
  NVIDIA's signed repository.
- CDI for the GPUs: the toolkit's `nvidia-cdi-refresh` units write `/var/run/cdi/nvidia.yaml` at boot and after a
  driver change.
- Container storage on local disk, not on the shared home folder: the desktop owner's storage is in
  `/var/cache/pai/<owner>/containers/storage`.
- User namespaces: one range of subordinate IDs for the desktop owner in `/etc/subuid` and `/etc/subgid`.

Run the install from your computer:

```bash
pai edh desktop install <desktop>
```

To repeat only the containers stage, add `--stages containers`. This has not run live yet.

```bash
pai edh desktop install <desktop> --stages containers
```

`pai edh container check` shows what is still missing. EDH installs and pins the NVIDIA driver, so never install or
replace it for containers.

<details><summary>Set up a desktop by hand, without the install</summary>

This has not run live yet. Do it once, as root:

1. Install Podman, `uidmap` and NVIDIA's `nvidia-container-toolkit`.
2. Generate the CDI specification at every boot, after EDH's bootstrap has installed the driver, for example from a
   oneshot systemd unit:

   ```bash
   nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml
   ```

3. Put rootless storage on local disk, because it does not work on the shared home's network file system. In
   `/etc/containers/storage.conf`, set `rootless_storage_path` to a local folder such as
   `/var/tmp/containers-$USER/storage`.
4. Add subordinate ID ranges to `/etc/subuid` and `/etc/subgid`. Without them, set `ignore_chown_errors = "true"` in
   `/etc/containers/storage.conf`.

</details>

## AWS access

`pull` and `login` use your own AWS sign-in on the desktop when there is one, for example after `aws sso login`.
Otherwise they use EDH's desktop role, the machine role that every desktop of the cluster shares. The `isaaclab-image`
add-on always uses that role.

The desktop role can pull only after the setup attaches the PAI Toolchain's ECR pull policy to it. The policy allows
`ecr:GetAuthorizationToken` and the three pull actions on `repository/<prefix>/*`, with no push, delete or listing.
To review it:

```bash
pai edh container policy --region <region>
```

Keep in mind that once the policy is on EDH's desktop role, every EDH user of the cluster can pull these images on
their desktop, read only. Pulling with the desktop role has not run live yet.

### Let the desktop role pull

The PAI Toolchain's code never attaches anything to EDH's roles. You create the policy in `edh-on-aws/infra` and
attach it with [`edh-on-aws/operator`](../operator/README.md#apply-the-changes), as in section OP-I3 of the setup runbook. That
runbook is the file `<prefix>-<cluster_id>.bundle.md` that step 4 of the
[one-time setup](../docs/one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh) writes to
`edh-on-aws/infra/build/`.

1. Edit `edh-on-aws/infra/terraform.tfvars` and set:

   ```hcl
   enable_desktop_containers = true
   ```

   Also set `desktop_ecr_repository_prefix` when your repositories are not under the `project_name`, which defaults
   to `physical-ai`.

2. Apply:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

3. Copy the new inputs file into `edh-on-aws/operator` and apply there:

   ```bash
   cd edh-on-aws/operator
   cp ../infra/build/<prefix>-<cluster_id>.operator.tfvars.json bundle.auto.tfvars.json
   terraform apply
   ```

## Security notes

The ECR password never appears on a command line, in output or in a log. After `login`, Podman keeps the login in
`$XDG_RUNTIME_DIR/containers/auth.json`, which is in memory and gone at sign-out. Docker keeps it in
`~/.docker/config.json` on the shared home folder, unless a credential helper is configured.

No port is ever published, and `--privileged` is never used. With `--network host`, which you must ask for, the
desktop's security group decides who can reach a server in the container.

Your EDH token never reaches a container. AWS credential variables reach it only when you pass them by name.

Only the PAI Toolchain's repositories are used, `physical-ai/*` or the prefix set with `--repository-prefix`. Other
registries are refused.

Rootless Podman is the default because Docker's daemon normally runs as root, so membership in the `docker` group
means root on the desktop.

## If something goes wrong

- `error: neither podman nor docker is installed on this machine`: run `pai edh desktop install <desktop>` from your
  computer. Its containers stage installs Podman.
- `error: ECR sign-in: access denied by IAM`: the AWS identity in use may not pull the images. Sign in with your
  own, or attach the ECR pull policy ([AWS access](#aws-access)).
- `error: physical-ai/isaac-lab:latest is not in ECR`, with a reason in parentheses: the tag does not exist. With
  your own AWS sign-in, list the tags with `aws ecr list-images --repository-name physical-ai/isaac-lab`.
- `error: isaac-lab:latest is not on this desktop (podman)`: pull it first with `pai edh container pull`, or add
  `--pull` to `run`.
- `warning: the GPUs are not passed: no CDI specification provides nvidia.com/gpu=all`: run
  `pai edh container check` and follow the hint on its `cdi` line.

More fixes are in [desktop and desktop-software problems](../docs/troubleshooting.md#desktop-and-desktop-software-problems).
