# `pai-isaacsim6`: the PAI GPU desktop image for EDH

The image behind the EDH software stacks `pai-isaacsim6`, `pai-isaacsim6-lite` and `pai-isaacsim6-candidate`. Baked
images and their stacks are **optional**: they speed up desktops for teams that have an EDH admin to register them.
Without them, engineers create desktops on EDH's default Ubuntu 24.04 x86_64 stack (whose default VDI profile already
allows `g6e` and `g7`) and install PAI's software with `pai edh desktop install`.

## How the bake works

`pai edh image bake` bakes the image the EDH-native way, with your own EDH token and your own AWS credentials. Without
`--execute` it is a dry run that prints the plan and the exact EDH and SSM requests.

1. **Builder.** A temporary EDH desktop (`paibake...`) through EDH's API, on EDH's own Ubuntu 24.04 x86_64 software
   stack, in the EDH project for image bakes (`pai-image-bake`). You own it like any desktop. While the bake runs,
   EDH keeps it up inside a schedule window that covers the time limits; after that window EDH stops an abandoned
   builder once it is idle.
2. **EDH's bootstrap.** The bake waits until EDH reports the builder running: EDH has installed the NVIDIA GRID
   driver of the cluster's configuration, DCV and its own packages. PAI never installs, upgrades or replaces the
   driver and never changes the kernel. If EDH's bootstrap fails, the bake stops; PAI does not work around it.
3. **Checks.** With your AWS credentials the bake checks EDH's tags on the builder's instance (this cluster, the bake
   project, you, this desktop) and runs EC2's dry run of `CreateImage`, before any long work.
4. **PAI's software.** PAI's SSM Command documents run on the builder through SSM Run Command, `$DEFAULT` versions
   only, each with a run id of its own: `image-prepare` (checks EDH's driver and kernel and installs the X boot unit
   below; never a driver, a kernel change or a reboot), `setup` (the same stages that `pai edh desktop install` runs
   on every desktop), the recipe's add-ons, then `image-generalize` (removes per-user and per-instance state, the
   builder's identity included, and keeps the installed software and its done markers). No other document and no
   shell command is sent.
5. **Capture.** EDH stops the builder; EC2 `CreateImage` makes a **private** AMI. The AMI and its snapshots carry
   `pai:protected=true`, `pai:stack`, `pai:recipe-version`, `pai:base-os=ubuntu2404`, `pai:builder=edh-desktop`,
   `pai:isaac-sim`, `pai:isaac-lab`, `pai:driver`, `pai:driver-min`, `pai:driver-source=edh-bootstrap`,
   `pai:kernel`, `pai:desktop-release`, `pai:bake-run` and `pai:manifest-sha256`. The AMI also carries
   `pai:validated=false`. There are no `edh:` tag keys, so EDH's image clean-up never selects PAI images.
6. **Clean-up.** EDH deletes the builder (its root volume goes with it; the AMI keeps its own snapshot). The command
   prints `pai edh admin stack create --from-image <ami-id>`.

A failed bake deletes the builder unless `--keep-builder-on-failure` is given. An AMI that is still being created
keeps the stopped builder until it is available. `pai edh image list --builders` finds builders that an interrupted
bake left behind; their owner deletes them with `pai edh desktop delete <desktop> --yes`.

```bash
pai edh image bake                    # the plan
pai edh image bake --execute --yes    # about 1.5 to 3 h on g6e.4xlarge
pai edh admin stack create --from-image <ami-id> --dry-run   # an EDH admin, then without --dry-run
```

## Before the first bake (one-time setup, optional)

| Who | What |
|---|---|
| Whoever applies PAI's Terraform | `edh-on-aws/infra` with `enable_desktop_software = true` and `enable_desktop_image_documents = true`: PAI's documents (including `image-prepare` and `image-generalize`), their log group, the settings parameter and the image policy |
| An EDH admin | Project `pai-image-bake` for the group `pai-image-owners`, with EDH's default Ubuntu 24.04 (x86_64) software stack attached, and the PAI maintainers in that group (bundle step OP-C4.1, optional part) |
| Account admin | Attaches the image policy to the PAI maintainers' own AWS identity (permission set or role; bundle step OP-A1) |

## What desktops from the image do

EDH runs its bootstrap again on every new desktop. It skips its driver install, because the driver is present, so
desktops run the driver that EDH installed on the builder. EDH writes the X configuration only when it installs the
driver itself, so the image's boot unit `pai-xconfig-busid` runs the same `nvidia-xconfig` command whenever the
desktop's GPUs sit at other PCI addresses (another size or family, a resized desktop). `pai edh desktop install` on
such a desktop finishes in minutes, because finished stages skip; test a new image with
`pai edh desktop install <desktop> --smoke --accept-eula` on a desktop of the candidate stack before users rely on it.

Re-bake when the cluster's GRID driver line changes, when the kernel must move, or for a new PAI desktop release
(older images still work: `install` updates the stale stages). The image carries EDH's own state from the cluster it
was baked on: register it on that cluster.

## Register an image as a stack (an EDH admin)

For a team that has a PAI image, one step creates or updates the stack and the PAI GPU profile `pai-gpu` (the
single-GPU `g6e` and `g7` sizes that the cluster allows and the Region offers); `--dry-run` prints the EDH API
payloads first:

```bash
pai edh admin stack create --from-image <ami-id> --yes
#    Or with the version catalog: test on the candidate stack first, then promote it to the user stack.
pai edh admin stack register --stack pai-isaacsim6-candidate --ami <ami-id> --execute
pai edh admin stack register --stack pai-isaacsim6 --ami <ami-id> --execute     # first time (profile pai-gpu)
pai edh admin stack rollover --stack pai-isaacsim6 --ami <ami-id> --execute     # every later image
```

After the first `create` or `register`, attach the stack to the EDH project of your users in the EDH admin UI
(Admin > Projects; the PAI stack commands never change projects): EDH shows a stack only to members of a project
that lists it. With one PAI GPU stack, `pai edh desktop create` picks it by itself; with several, put the id that the
command prints into `edh.softwareStackId` in `config.json`.

## Versions, rollover and rollback

SSM `/physical-ai/edh/images/<stack>` keeps two versions per stack: **N**, the AMI the EDH stack uses, and
**N-1**, the rollback target.

| Command | EDH change | Catalog |
|---|---|---|
| `pai edh admin stack create --from-image A` | Creates or updates the PAI GPU profile `pai-gpu` and the stack, bound to it; nothing is written when both already match | N = A |
| `pai edh admin stack register --stack S --ami A` | Creates the VDI profile if it is missing (for `pai-isaacsim6`: `pai-gpu`, with the sizes `create` would choose), then the stack; the share scope is fixed at creation (`project`, `none` for candidate stacks) | N = A |
| `pai edh admin stack rollover --stack S --ami B` | Points the stack at B and keeps every other setting (EDH clears what an update does not send, so all current values are sent) | N = B, N-1 = A |
| `pai edh admin stack rollover --stack S --rollback` | Points the stack back at N-1 | N and N-1 swap |
| `pai edh admin stack retire --stack S [--with-profile]` | Deactivates the stack (and the profile if nothing else uses it) | marked retired |
| `pai edh admin stack status` | none | shows each stack next to its catalog |

`create` applies unless `--dry-run` is given; the other commands are dry runs unless `--execute` is given. Desktops that already exist keep their AMI; desktops
created afterwards get the new one. An AMI that is neither N nor N-1 of any stack may be deregistered by its
owner once no desktop needs it (the command prints which one dropped out).

## Permissions

| Who | Needs |
|---|---|
| A PAI maintainer (bake) | An EDH user in `pai-image-owners` with their own token (`pai edh login`). AWS: the PAI image policy (SSM Run Command of PAI's documents on desktops of `pai-image-bake` only; EC2 `CreateImage` of those desktops, with `pai:protected` and `pai:stack` tags; describe and read calls). No `AWS-RunShellScript`, no `iam:PassRole`, no instance, security-group or image-sharing rights. The shared role of an EDH desktop is refused |
| An EDH admin (stack commands) | Their own EDH admin token from `pai edh login --user <admin> --role operator` (the operator role's scope includes the paths that `pai edh admin stack scope` prints); AWS `ec2:DescribeImages`, `ec2:DescribeInstanceTypes`, `ec2:DescribeInstanceTypeOfferings`, `ssm:GetParameter`, `ssm:GetParameters` on `/edh/<cluster_id>/configuration/*` and `ssm:PutParameter` on `/physical-ai/edh/images/*`. A regular user's token is refused before anything changes |

## Files

| File | Role |
|---|---|
| [`versions.env`](versions.env) | The recipe: version, builder size and disk, setup stages, add-ons, tested EDH release (the software pins live with the setup stages in `edh-on-aws/desktop`); bump `RECIPE_VERSION` on any change |
| [`../../desktop/image/pai-xconfig-busid`](../../desktop/image/pai-xconfig-busid), [`pai-xconfig-busid.service`](../../desktop/image/pai-xconfig-busid.service) | The boot unit that `image-prepare` installs (embedded in that document): X configuration for the desktop's GPUs; never touches the driver |

The NVIDIA GRID driver may be used only on AWS instances with the supported GPUs; Isaac Sim and Isaac Lab are
subject to NVIDIA's licences, which every user accepts when Isaac Sim first starts.
