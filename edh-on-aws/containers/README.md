# PAI containers on EDH desktops

`pai edh container` runs PAI's images from Amazon ECR on EDH GPU desktops with rootless Podman. The GPUs reach a
container through the NVIDIA Container Toolkit's CDI specification (`--device nvidia.com/gpu=all`). Docker is the
fallback when Podman is missing, or when `PAI_CONTAINER_RUNTIME=docker` is set. Only PAI's own repositories
in Amazon ECR (`physical-ai/*` unless `--repository-prefix` says otherwise) are used. References to other
registries are refused.

| Command | What it does |
|---|---|
| `pai edh container login` | Signs Podman in to the PAI registry for 12 hours. The password reaches Podman on stdin only |
| `pai edh container pull NAME[:TAG]` | Looks up the digest of the tag in ECR, pulls exactly that digest and tags it locally |
| `pai edh container run NAME[:TAG] [-- COMMAND]` | Runs the local digest with the GPUs and exits with the container's exit code |
| `pai edh container list` | Lists the PAI images on this desktop |
| `pai edh container check` | Checks the runtime, rootless mode, storage, GPUs, CDI and AWS credentials (read-only; exit code 9 on a failure) |
| `pai edh container policy` | Renders [`ecr-pull-policy.json`](ecr-pull-policy.json) for the account and Region, for review |

These commands use AWS, not the EDH API, and need no EDH sign-in.

## AWS access

`login` and `pull` use the default AWS credential chain:

- your own sign-in, for example `aws sso login` with IAM Identity Center;
- or, on an EDH desktop without your own sign-in, the desktop's instance role (EDH's desktop role). It can pull
  only after the read-only ECR policy is attached to that role, once, in the one-time setup.

The policy allows `ecr:GetAuthorizationToken`, which has no resource-level form, and the three pull actions on
`repository/<prefix>/*`. It allows nothing else: no push, delete or listing.

The policy is part of PAI's Terraform and of the one-time setup:

```bash
# 1. PAI administrator: in edh-on-aws/infra, set enable_desktop_containers = true (and
#    desktop_ecr_repository_prefix when the repositories are not under the project name), then apply.
terraform -chdir=edh-on-aws/infra apply
terraform -chdir=edh-on-aws/infra output desktop_ecr_policy     # the PAI policy and EDH's desktop role
# 2. Whoever does the one-time setup: bundle step OP-I3 attaches it to EDH's desktop role
#    (edh-on-aws/operator, or the runbook's aws iam attach-role-policy line), then checks it:
pai edh admin bundle verify --aws
```

`pai edh container policy --region <region>` prints the same document for review. Every desktop of the cluster
shares EDH's desktop role. Once the policy is attached, every EDH user can pull the PAI images on their desktop
(read only). The teardown (step OP-T2) detaches it again; images that were already pulled keep working. PAI's code
never attaches anything to EDH's roles.

## What the desktop needs

EDH's default Ubuntu 24.04 x86_64 stack has no container runtime. EDH installs and pins the NVIDIA driver; never
install or replace it for containers. Each desktop needs, set up once as root:

1. **Packages.** Podman, `uidmap`, and NVIDIA's `nvidia-container-toolkit` package.
2. **CDI specification.** Generated at every boot, after EDH's bootstrap has installed the driver:
   `nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml`, for example from a oneshot systemd unit.
3. **Storage on local disk.** The shared home is on a network file system, where rootless container storage does
   not work. Set `rootless_storage_path` in `/etc/containers/storage.conf` to a folder on local disk with room for
   the images, for example `/var/tmp/containers-$USER/storage`.
4. **User namespaces for directory users.** Subordinate ID ranges in `/etc/subuid` and `/etc/subgid`. Without
   them, set `ignore_chown_errors = "true"` in `/etc/containers/storage.conf` (single-ID mapping).

The `containers` stage of PAI's desktop setup document sets all of this up: `pai edh desktop install <desktop>`
(or `--stages containers`), sent with your own AWS identity ([`../desktop/README.md`](../desktop/README.md)). A PAI
desktop image carries it too. `pai edh container check` shows what is still missing.

## Use

```bash
pai edh container pull isaac-lab:latest
pai edh container run isaac-lab -- nvidia-smi -L
pai edh container run isaac-lab -v ~/work:/workspace/work -e HF_TOKEN -- python train.py
pai edh container run isaac-lab --dry-run -- nvidia-smi    # print the runtime command only
```

- **Command.** Put it after `--`, so that its options are not read as options of `run`.
- **Variables.** `--env NAME=VALUE` is for plain settings. For a secret, export it in your shell and pass only its
  name (`-e HF_TOKEN`), so the value never appears on a command line. Values that look like secrets are refused.
  `PAI_EDH_TOKEN` never reaches a container, and AWS credential variables only when you pass them by name.
- **GPUs.** `--gpu auto` passes them when the desktop has them and the CDI specification lists them. `--gpu on`
  fails without them; `--gpu off` never passes them.
- **Windows.** `--gui` passes `DISPLAY` and the X11 sockets (read-only), and runs `xhost +SI:localuser:$USER`:
  only your own user may open windows.
- **Network.** No port is ever published. `--network host` and `--ipc host` are used only when you ask for them.
  With `--network host`, a server in the container listens on the desktop's network interfaces, and the desktop's
  security group decides who can reach it. `--privileged` and the runtime's socket are never used.
- **Volumes.** `--volume` mounts your own data and code folders. It refuses the host's system folders (`/`, `/etc`,
  `/run`, `/proc`, `/sys`, `/dev`, `/boot`, the runtimes' storage under `/var/lib`), every folder that contains one
  of them (such as `/var`), your runtime folder (`$XDG_RUNTIME_DIR`, which holds Podman's registry login) and every
  folder that holds a container runtime's socket.

## Security notes

- **The ECR password** never appears on a command line, in output or in a log.
  - `login` hands it to the runtime on stdin. Podman keeps the login in `$XDG_RUNTIME_DIR/containers/auth.json`,
    which is in memory and gone at sign-out. Docker keeps it in `~/.docker/config.json`, on the shared home,
    unless a credential helper is configured.
  - `pull` writes it into an owner-only temporary auth file, in `$XDG_RUNTIME_DIR` when available, and removes the
    file right after the pull.
- **Pinning.** Pulls are pinned by digest, and `run` starts the local digest of the image.
- **Docker.** Docker's daemon normally runs as root, so membership in the `docker` group is root on the desktop.
  That is why rootless Podman is the default.
