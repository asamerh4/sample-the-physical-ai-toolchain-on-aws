# The baked desktop image `pai-isaacsim6`

A baked image is a private AMI with Isaac Sim, Isaac Lab, containers and the `pai` CLI already installed. It is an
optional speed-up: EDH's default Ubuntu 24.04 stack already allows `g6e` and `g7` desktops, and
`pai edh desktop install` puts the same software on any of them ([GPU desktops](../../docs/gpu-desktop.md)). Baking
and registering an image have not run live yet.

In EDH, a software stack is the OS image that a desktop starts from. Each stack names one VDI profile, the list of
desktop sizes that the stack allows. This image backs three stacks: `pai-isaacsim6` for engineers,
`pai-isaacsim6-lite` for `g6` desktops with one L4 GPU, and `pai-isaacsim6-candidate` for tests.

The NVIDIA GRID driver may be used only on the AWS GPU instances that its license covers. Isaac Sim and Isaac Lab
fall under NVIDIA's licenses, which each user accepts when Isaac Sim first starts.

## Prepare the account for bakes

These are optional parts of the one-time setup. The OP sections named below are in the setup runbook, the file that
step 4 of the [one-time setup](../../docs/one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh) writes
to `edh-on-aws/infra/build/`.

1. Edit `edh-on-aws/infra/terraform.tfvars` and set:

   ```hcl
   enable_desktop_software        = true
   enable_desktop_image_documents = true
   ```

2. Apply. This deploys the image documents and creates the image policy.

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

3. In the EDH portal, create the group `pai-image-owners` and add yourself (runbook section OP-C6).
4. Under Admin > Projects, create the project `pai-image-bake` for that group, and attach EDH's default Ubuntu 24.04
   (x86_64) stack to it (OP-C4.1).
5. Attach the image policy to your own AWS identity, a permission set or an IAM role (OP-A1). This output names it:

   ```bash
   terraform -chdir=edh-on-aws/infra output desktop_image_policy
   ```

## Bake an image

`pai edh image bake` bakes with your own EDH sign-in and your own AWS credentials. Without `--execute` it is a dry
run that prints the plan, a cost estimate when the price is known, and the exact EDH and SSM requests.

1. Review the plan:

   ```bash
   pai edh image bake
   ```

2. Start the bake. The CLI estimates 1.5 to 3 hours on its default builder, a `g6e.4xlarge`.

   ```bash
   pai edh image bake --execute --yes
   ```

The bake then runs on its own:

1. EDH creates a temporary builder desktop, `paibake...`, on its own Ubuntu 24.04 stack in the project
   `pai-image-bake`. You own it like any desktop.
2. EDH's bootstrap installs the cluster's NVIDIA GRID driver, Amazon DCV and EDH's own packages. The PAI Toolchain
   never installs or replaces the driver and never changes the kernel. If the bootstrap fails, the bake stops.
3. Before the long work, the bake checks EDH's tags on the builder and runs EC2's dry run of `CreateImage`.
4. SSM Run Command sends the PAI Toolchain's documents and nothing else. `image-prepare` checks EDH's driver and
   kernel. `setup` runs the same stages as `pai edh desktop install`, followed by the recipe's add-ons.
   `image-generalize` removes per-user and per-instance state, the builder's identity included.
5. EDH stops the builder, and EC2 creates a private AMI. The AMI and its snapshots carry `pai:` tags such as
   `pai:stack` and `pai:protected=true`, and the AMI also carries `pai:validated=false`. They carry no `edh:` tags,
   so EDH's image clean-up never selects them.
6. EDH deletes the builder, and the command prints the next step,
   `pai edh admin stack create --from-image <AMI id>`.

A failed bake deletes the builder unless you pass `--keep-builder-on-failure`. To find builders that an interrupted
bake left behind:

```bash
pai edh image list --builders
```

Delete each one:

```bash
pai edh desktop delete <desktop> --yes
```

## Register the image as a stack

Registering turns the image into a stack that engineers can pick in EDH. It needs your EDH admin sign-in:

```bash
pai edh login --user <admin user> --role operator
```

The stack commands never change EDH projects, and EDH shows a stack only to members of a project that lists it.

### Register in one step

`create` makes or updates the stack `pai-isaacsim6` and its VDI profile `pai-gpu`. The profile lists the single-GPU
`g6e` and `g7` sizes that the cluster allows and the Region offers. Its dry run prints the EDH API payloads and
changes nothing:

```bash
pai edh admin stack create --from-image <AMI id> --dry-run
```

Then create the stack:

```bash
pai edh admin stack create --from-image <AMI id> --yes
```

### Or test on a candidate stack first

This tests each image before it reaches engineers.

1. Register the image on the candidate stack:

   ```bash
   pai edh admin stack register --stack pai-isaacsim6-candidate \
     --ami <AMI id> --execute
   ```

   Then attach `pai-isaacsim6-candidate` to the project `pai-image-bake` under Admin > Projects (runbook section
   OP-C4.2).

2. Create a desktop on the candidate stack, and run the install with its smoke test from your computer. Finished
   stages skip, so only the checks, the stale stages and the smoke test run.

   ```bash
   pai edh desktop install <desktop> --smoke --accept-eula
   ```

3. Put the image on the user stack. The first time, `register` creates the stack with the profile `pai-gpu`:

   ```bash
   pai edh admin stack register --stack pai-isaacsim6 --ami <AMI id> --execute
   ```

   For every later image, `rollover` replaces the AMI:

   ```bash
   pai edh admin stack rollover --stack pai-isaacsim6 --ami <AMI id> --execute
   ```

### Show the stack to engineers

After the first `create` or `register` of `pai-isaacsim6`, attach it to your EDH desktop project, `pai` by default,
under Admin > Projects (runbook section OP-C4.3). Engineers then see it when they create a desktop in the portal.

`pai edh desktop create` picks the one PAI Toolchain GPU stack that fits, and has not run live yet. With several such
stacks, set one:

```bash
pai config set edh.softwareStackId <stack id>
```

## Versions, rollover and rollback

The SSM parameter `/physical-ai/edh/images/<stack>` keeps two versions per stack: N, the AMI that the stack uses now,
and N-1, the AMI to roll back to. Existing desktops keep their AMI, and only new desktops get the new one.

What each stack command changes:

- `pai edh admin stack create --from-image A` creates or updates the profile `pai-gpu` and the stack bound to it, and
  records N = A. Nothing changes when both match.
- `pai edh admin stack register --stack S --ami A` creates the stack, and its profile if missing, and records N = A.
  The stack's share scope, who may join a desktop session, is fixed at this point: `project`, or `none` for
  candidates.
- `pai edh admin stack rollover --stack S --ami B` points the stack at B, keeps every other setting, and records
  N = B and N-1 = A.
- `pai edh admin stack rollover --stack S --rollback` points the stack back at N-1, and swaps N and N-1.
- `pai edh admin stack retire --stack S [--with-profile]` deactivates the stack, and its profile if nothing else uses
  it, and marks the stack retired in the record.
- `pai edh admin stack status` changes nothing. It shows each stack next to its record.

`create` applies unless you pass `--dry-run`. The other commands are dry runs unless you pass `--execute`, so a
rollback of the user stack is:

```bash
pai edh admin stack rollover --stack pai-isaacsim6 --rollback --execute
```

An AMI that is neither N nor N-1 of any stack may be deregistered by its owner once no desktop needs it. The command
prints which AMI dropped out.

## How desktops from the image start

EDH runs its bootstrap again on every new desktop. It skips its driver install because the driver is already there,
so desktops run the driver that EDH installed on the builder.

EDH writes the X configuration only when it installs the driver itself. The image's boot unit `pai-xconfig-busid`
therefore runs the same `nvidia-xconfig` command whenever the GPUs sit at other PCI addresses. That happens on
another size or family, or after a resize.

Bake again when the cluster's GRID driver branch changes, when the kernel must move, or for a new release of the
desktop software. On desktops from an older image, `pai edh desktop install` updates the stale stages.

The image carries EDH's state from the cluster it was baked on, so register it on that cluster only.

## Permissions

To bake an image, you need an EDH user in the group `pai-image-owners`, signed in with `pai edh login`, and the image
policy on your own AWS identity. The bake refuses the desktop's shared machine role.

The image policy allows SSM Run Command of the PAI Toolchain's documents on desktops of `pai-image-bake` only. It
also allows EC2 `CreateImage` of those desktops with the tags `pai:protected` and `pai:stack`, and describe calls. It
never grants `AWS-RunShellScript`, `iam:PassRole`, `ssm:StartSession`, image sharing, deregistration, or instance
start, stop or terminate.

To run the stack commands, you need your EDH admin sign-in from `pai edh login --user <admin user> --role operator`.
Its scope includes the paths that `pai edh admin stack scope` prints, and a regular user's sign-in is refused before
anything changes. On AWS, you need:

- `ec2:DescribeImages`, `ec2:DescribeInstanceTypes` and `ec2:DescribeInstanceTypeOfferings`
- `ssm:GetParameters` on `/edh/<cluster_id>/configuration/*`
- `ssm:GetParameter` and `ssm:PutParameter` on `/physical-ai/edh/images/*`

## Files

[`versions.env`](versions.env) is the recipe: the version, the builder size and disk, the stages, the add-ons and
the tested EDH release. Bump `RECIPE_VERSION` on any change.

The boot unit [`pai-xconfig-busid`](../../desktop/image/pai-xconfig-busid), with
[`pai-xconfig-busid.service`](../../desktop/image/pai-xconfig-busid.service), is what `image-prepare` installs. It
writes the X configuration for the desktop's GPUs and never touches the driver.

The software versions live with the install stages in [`edh-on-aws/desktop`](../../desktop/README.md), not here.
