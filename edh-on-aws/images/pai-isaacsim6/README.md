# `pai-isaacsim6`: the PAI GPU desktop image for EDH

Status (2026-12-21): [not tested live](../../README.md#validation-status). No image has been baked or registered on a
live cluster yet.

> **Optional.** You do not need a baked image. EDH's default Ubuntu 24.04 stack already allows `g6e` and `g7`
> desktops. `pai edh desktop install` puts the same software on any of them
> ([Get a GPU desktop](../../docs/gpu-desktop.md)).

What you get: a private desktop image (an AMI, Amazon Machine Image) with Isaac Sim, Isaac Lab, containers and the
`pai` CLI already installed. The CLI estimates a bake at 1.5 to 3 hours on its default builder, a `g6e.4xlarge`.

**Licenses.** The NVIDIA GRID driver may be used only on the AWS GPU instances that its license covers. Isaac Sim and
Isaac Lab fall under NVIDIA's licenses, which each user accepts when Isaac Sim first starts.

In EDH (Engineering Development Hub), a software stack is the OS image that a desktop starts from. Each stack names
one VDI profile: the list of desktop sizes that it allows. This image backs three stacks: `pai-isaacsim6` for users,
`pai-isaacsim6-lite` for `g6` desktops with one L4 GPU, and `pai-isaacsim6-candidate` for tests.

## How the bake works

`pai edh image bake` bakes the image with your own EDH sign-in and your own AWS credentials. Without `--execute` it is
a dry run: it prints the plan, a cost estimate when the price is known, and the exact EDH and SSM requests.

```bash
pai edh image bake                    # not tested live: the plan only
pai edh image bake --execute --yes    # not tested live: an estimate of 1.5 to 3 h on g6e.4xlarge
```

1. **Builder.** EDH creates a temporary desktop (`paibake...`) on its own Ubuntu 24.04 stack, in the image-bake
   project `pai-image-bake`. You own it like any desktop.
2. **EDH's bootstrap.** EDH installs the cluster's NVIDIA GRID driver, Amazon DCV (the remote display) and its own
   packages. PAI never installs or replaces the driver and never changes the kernel. If the bootstrap fails, the bake
   stops.
3. **Checks.** Before the long work, the bake checks EDH's tags on the builder and runs EC2's dry run of
   `CreateImage`.
4. **PAI's software.** SSM Run Command, the AWS Systems Manager feature that runs scripts on a machine, sends PAI's
   documents and nothing else. `image-prepare` checks EDH's driver and kernel. `setup` runs the same stages as
   `pai edh desktop install`, and the recipe's add-ons follow. `image-generalize` removes per-user and per-instance
   state, the builder's identity included.
5. **Capture.** EDH stops the builder, and EC2 creates a **private** AMI. The AMI and its snapshots carry `pai:` tags,
   such as `pai:stack` and `pai:protected=true`, and the AMI also carries `pai:validated=false`. They carry no `edh:`
   tags, so EDH's image clean-up never selects them.
6. **Clean-up.** EDH deletes the builder. The command prints the next step,
   `pai edh admin stack create --from-image <ami-id>`.

A failed bake deletes the builder unless you pass `--keep-builder-on-failure`. `pai edh image list --builders` finds
builders that an interrupted bake left behind. Delete each one with `pai edh desktop delete <desktop> --yes`.

## Before the first bake (one-time setup, optional)

These are optional parts of the one-time setup (not tested live):

1. In `edh-on-aws/infra`, set `enable_desktop_software = true` and `enable_desktop_image_documents = true`, then
   apply. This deploys the image documents and creates the image policy.
2. In the EDH portal, create the group `pai-image-owners` and add yourself (runbook step OP-C6). Under
   Admin > Projects, create the project `pai-image-bake` for that group, and attach EDH's default Ubuntu 24.04
   (x86_64) stack to it (OP-C4.1).
3. Attach the image policy to your own AWS identity, a permission set or an IAM role (OP-A1). The
   `desktop_image_policy` output of `edh-on-aws/infra` names it.

## Register an image as a stack (an EDH admin)

Not tested live. These commands need your EDH admin sign-in: `pai edh login --user <admin> --role operator`. The
stack commands never change EDH projects, and EDH shows a stack only to members of a project that lists it.

**One stack in one step.** `create` makes or updates the stack `pai-isaacsim6` and its VDI profile `pai-gpu`. The
profile lists the single-GPU `g6e` and `g7` sizes that the cluster allows and the Region offers.

```bash
# not tested live
pai edh admin stack create --from-image <ami-id> --dry-run
pai edh admin stack create --from-image <ami-id> --yes
```

The dry run prints the EDH API payloads and changes nothing.

**Test first, then give it to users.** Test each image on the candidate stack before it reaches the user stack:

1. Register the image on the candidate stack, then attach `pai-isaacsim6-candidate` to the project `pai-image-bake`
   under Admin > Projects (runbook step OP-C4.2).

   ```bash
   pai edh admin stack register --stack pai-isaacsim6-candidate --ami <ami-id> --execute    # not tested live
   ```

2. Create a desktop on the candidate stack, and run the install with its smoke test from your computer. Finished
   stages skip, so only the checks, the stale stages and the smoke test run.

   ```bash
   pai edh desktop install <desktop> --smoke --accept-eula    # tested live, on EDH's default stack only
   ```

3. Put the image on the user stack: `register` the first time, `rollover` for every later image.

   ```bash
   # not tested live
   pai edh admin stack register --stack pai-isaacsim6 --ami <ami-id> --execute     # first time (profile pai-gpu)
   pai edh admin stack rollover --stack pai-isaacsim6 --ami <ami-id> --execute     # every later image
   ```

After the first `create` or `register` of `pai-isaacsim6`, attach it to your EDH desktop project (default `pai`)
under Admin > Projects (runbook step OP-C4.3). Users then see it when they create a desktop in the portal.
`pai edh desktop create` (not tested live) picks the one PAI GPU stack that fits. With several, set one with
`pai config set edh.softwareStackId <id>`.

## Versions, rollover and rollback

The SSM parameter `/physical-ai/edh/images/<stack>` keeps two versions per stack: **N**, the AMI that the stack uses
now, and **N-1**, the AMI to roll back to.

| Command | What changes in EDH | Version record |
|---|---|---|
| `pai edh admin stack create --from-image A` | Creates or updates the profile `pai-gpu` and the stack, bound to it. Nothing changes when both match. | N = A |
| `pai edh admin stack register --stack S --ami A` | Creates the stack, and its profile if missing. Its share scope, who may join a desktop session, is fixed then: `project`, or `none` for candidates. | N = A |
| `pai edh admin stack rollover --stack S --ami B` | Points the stack at B and keeps every other setting | N = B, N-1 = A |
| `pai edh admin stack rollover --stack S --rollback` | Points the stack back at N-1 | N and N-1 swap |
| `pai edh admin stack retire --stack S [--with-profile]` | Deactivates the stack, and its profile if nothing else uses it | marked retired |
| `pai edh admin stack status` | Nothing: it only reads | shows each stack next to its record |

`create` applies unless you pass `--dry-run`. The other commands are dry runs unless you pass `--execute`.

Existing desktops keep their AMI, and only new desktops get the new one. An AMI that is neither N nor N-1 of any
stack may be deregistered by its owner once no desktop needs it. The command prints which AMI dropped out.

## What desktops from the image do

EDH runs its bootstrap again on every new desktop. It skips its driver install because the driver is already there,
so desktops run the driver that EDH installed on the builder.

EDH writes the X configuration only when it installs the driver itself. So the image's boot unit `pai-xconfig-busid`
runs the same `nvidia-xconfig` command whenever the GPUs sit at other PCI addresses. That happens on another size or
family, or after a resize.

Bake again when the cluster's GRID driver branch changes, when the kernel must move, or for a new PAI desktop
release.
On desktops from an older image, `pai edh desktop install` updates the stale stages. The image carries EDH's state
from the cluster it was baked on, so register it on that cluster only.

## Permissions

To bake an image, you need:

- an EDH user in the group `pai-image-owners`, signed in with `pai edh login`;
- the PAI image policy on your own AWS identity. The bake refuses the desktop's shared machine role.

The image policy allows SSM Run Command of PAI's documents on desktops of `pai-image-bake` only. It also allows EC2
`CreateImage` of those desktops with the tags `pai:protected` and `pai:stack`, and describe calls. It never grants
`AWS-RunShellScript`, `iam:PassRole`, `ssm:StartSession`, image sharing, deregistration, or instance start, stop or
terminate.

To run the stack commands, you need:

- your EDH admin sign-in from `pai edh login --user <admin> --role operator`. Its scope includes the paths that
  `pai edh admin stack scope` prints. A regular user's sign-in is refused before anything changes.
- AWS `ec2:DescribeImages`, `ec2:DescribeInstanceTypes` and `ec2:DescribeInstanceTypeOfferings`. Add
  `ssm:GetParameters` on `/edh/<cluster_id>/configuration/*`, and `ssm:GetParameter` and `ssm:PutParameter` on
  `/physical-ai/edh/images/*`.

## Files

| File | What it holds |
|---|---|
| [`versions.env`](versions.env) | The recipe: version, builder size and disk, stages, add-ons and the tested EDH release. Bump `RECIPE_VERSION` on any change. |
| [`../../desktop/image/pai-xconfig-busid`](../../desktop/image/pai-xconfig-busid), [`pai-xconfig-busid.service`](../../desktop/image/pai-xconfig-busid.service) | The boot unit that `image-prepare` installs. It writes the X configuration for the desktop's GPUs and never touches the driver. |

The software versions live with the install stages in [`edh-on-aws/desktop`](../../desktop/README.md), not here.

## Next

- [Get a GPU desktop with Isaac Sim and Isaac Lab](../../docs/gpu-desktop.md)
- [PAI desktop software: the stages that a bake installs](../../desktop/README.md)
- [The setup runbook, step by step](../../docs/reference/setup-steps.md)
