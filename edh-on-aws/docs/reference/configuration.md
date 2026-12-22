# Settings and choices

This page lists the decisions to make before the one-time setup, where the CLI reads each setting, and the rules
behind GPU desktops. Engineers rarely need it: after one `pai edh login`, the CLI remembers the cluster, the portal,
the user name and the certificate pin.

## Values to decide before the setup

Decide these before the [one-time setup](../one-time-setup.md). Terraform and the CLI read everything else from EDH's
own record of the cluster. Names such as `edh_topology` are variables of `edh-on-aws/infra`, and names that start
with `edh.` are keys of `config.json`. The site file is your desktop-software settings file, kept outside the
repository.

**Cluster and network.** The PAI Toolchain uses the AWS account and Region of your EDH 26.11.x cluster, set with
`edh_cluster_id` and `aws_region`. By default it runs inside EDH's network (`edh_topology`). The alternative, a
separate network for the PAI Toolchain connected by peering, has not run live. The address range,
`pai_secondary_cidr`, is a free /16 to /24 range that overlaps nothing in EDH's network. `10.0.0.0/16`,
`10.1.0.0/16` and `100.64.0.0/16` are refused. Start with a free /16.

**Install identity.** One AWS identity sends the PAI Toolchain's install scripts to desktops, and it is never the
identity that applies Terraform. Use an IAM Identity Center permission set. Runbook step OP-A1 sets it up, in the
setup runbook that [step 4 of the one-time setup](../one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh)
writes to `edh-on-aws/infra/build/`. By default, this identity may install on every desktop of the cluster.
`desktop_owner_principal_tag` limits it to each user's own desktops; that needs IAM Identity Center and has not run
live.

**Desktops.** The EDH desktop project is the EDH project your desktops are billed to: `desktop_project` in
Terraform, `edh.project` in `config.json`, `pai` by default. It is not the PAI Toolchain's `project_name`. A desktop
has one single-GPU size, `edh.instanceType`, plus sizes to try when AWS has no capacity,
`edh.fallbackInstanceTypes`. Start with `g6e.4xlarge`, then `g6e.8xlarge`.

Each desktop's availability, `edh.availabilityDefault`, is
[workday hold, on-demand or reserved](#the-three-availability-options). Start with workday hold. Reserved desktops
need capacity reservations that the PAI Toolchain owns (`capacity_reservations`), billed around the clock. Start
without them.

**Desktop software.** It is on by default (`enable_desktop_software`). The site file holds the pai CLI commit, the
portal URL and its pin. Two extras are off by default and have not run live: containers
(`enable_desktop_containers`) and a shared `/apps` copy of `pai`.

**Training.** Jobs run on AWS Batch queues for the deployed components (`enable_batch_front_door`,
`catalog_enabled`), plus Amazon EKS if you want it ([jobs on EKS](../run-on-eks.md)). Start with Isaac Lab on AWS
Batch.

**Budgets and quotas.** Set a monthly desktop budget (`desktop_budget_limit_usd`) with alert emails
(`budget_alert_emails`). A training budget is optional. In Service Quotas, the account needs On-Demand vCPU quota
for G and VT instances, for desktops plus training. To start, quota for your desktop plus one job is enough.

**Portal certificate.** EDH's self-signed certificate works with a pin. A private CA or a publicly trusted
certificate works too ([trust modes](security.md#certificate-trust-and-pins)). The pin goes into `--tls-pin` and
into the site file. Start with the pin.

## Where the CLI finds each setting

The CLI takes each setting from the first place that sets it:

1. A command-line flag, such as `pai edh --cluster-id <cluster id>`.
2. An environment variable, such as `PAI_EDH_CLUSTER`.
3. The `edh` block of `config.json` in your clone, including its `edh.clusters` overrides.
4. What your last `pai edh login` on this computer remembered: cluster id, portal, user name and pin.
5. On a desktop with the PAI Toolchain's software, `/etc/pai/config.json`, which the desktop install writes from your
   site file.

The Region is the exception: `edh.region` in `config.json` wins over the environment. Without it, the CLI uses
`AWS_DEFAULT_REGION`, then `aws.region`, then your AWS profile's Region. The committed `config.json` sets
`aws.region` to `us-east-2` for the rest of the PAI Toolchain. So when EDH runs in another Region, set `edh.region`
or `AWS_DEFAULT_REGION`.

`pai edh login` never writes `config.json`. It remembers your cluster id, portal, user name and pin outside the
repository, as the fourth place in the order above.

The CLI trusts `/etc/pai/config.json` only when root owns it and its folder, and nobody else can write them. It
reads only `clusterId`, `endpoint`, `tlsPinSha256`, `caBundle` and `region`, and only for its own cluster and portal.
One invalid value drops the whole file.

To change a key of `config.json`, set it with `pai config set` and check the result. The command writes the value
into `config.json` in your clone. For a list, separate the values with commas. Keep such edits out of a public
repository.

```bash
pai config set edh.project <project>
pai edh doctor
```

## Write the team settings once

A team writes its settings once into the `edh` block of its fork. Every clone of the fork then signs in with
`pai edh login --user <user>` and nothing else. Working alone, skip this: `pai edh login` remembers what your
computer needs.

`pai edh init` reads EDH's record of the cluster with your AWS credentials, read only. It verifies the portal, prints
the change as a diff, and writes only the team keys of the `edh` block. It never writes a token, a password, a user
name or an AWS profile. Apart from `--refresh`, it has not run live.

1. Check the change first. `--dry-run` prints it and writes nothing.

   ```bash
   pai edh init --cluster-id <cluster id> \
     --tls-pin-from-acm <certificate ARN> \
     --project <project> \
     --dry-run
   ```

2. Write the team keys:

   ```bash
   pai edh init --cluster-id <cluster id> \
     --tls-pin-from-acm <certificate ARN> \
     --project <project>
   ```

   In place of `--tls-pin-from-acm`, pass `--tls-pin-sha256 <sha256>` for a pin you already have,
   `--ca-bundle <file>` for a private CA, or nothing for a trusted certificate. Without AWS credentials, add
   `--endpoint <portal URL> --no-discover`, and pin with `--tls-pin-sha256`.

3. Record what you deployed. `--refresh` also writes `edh.batch`, `edh.runs`, `edh.catalog` and `edh.eks`. It needs
   your AWS credentials, and you run it again after each change of the deployment. EKS runs need `edh.eks`; Batch
   runs do not need `edh.runs`.

   ```bash
   pai edh init --refresh
   ```

4. Commit the block to your team's own fork only, never to a public repository. Once the block holds team values,
   the public hygiene test fails in the fork, so deselect it there:

   ```bash
   pytest --deselect \
     tests/test_edh_hygiene.py::test_the_committed_edh_block_holds_no_identifying_value
   ```

`pai edh doctor` checks the block (`cfg.team`), and `pai edh doctor --aws` compares it with EDH's record
(`edh.team`). Run `pai edh init` again after an EDH upgrade or a new portal certificate.

## Keys of the edh block

The keys sit in the `edh` block of [`config.json`](../../../config.json), in camelCase or snake_case. A key's default
is its committed value, or the built-in one when the key is absent. Keep personal values, such as your user name and
AWS profile, out of committed files.

| Key (`edh.`) | Default | What it sets | Set by |
|---|---|---|---|
| `clusterId` | empty | The EDH cluster id: `edh-` plus letters or digits | `pai edh init` |
| `endpoint` | empty | The portal URL, `https://host[:port]` only | `pai edh init` |
| `user` | empty | Your EDH user name. Personal: leave it empty and let `pai edh login` remember it | You |
| `tlsPinSha256` | empty | The pin of EDH's self-signed portal certificate | `pai edh init` |
| `caBundle` | empty | The PEM file of a private CA. A relative path starts at the folder of `config.json` | `pai edh init` |
| `region` | empty | The AWS Region of EDH and of your token secret | `pai edh init`, you |
| `tlsCertAcmArn`, `version`, `vpcId` | empty | Where the pin came from, the EDH release and EDH's network, for checks | `pai edh init` |
| `desktopSubnets` | empty | EDH's private subnets and their zones, for reserved desktops | `pai edh init` |
| `awsProfile` | empty: the default chain | The AWS profile that the CLI uses. Personal | You |
| `tokenSecretId` | `physical-ai/edh/<cluster_id>/<user>` | The Secrets Manager secret of your token | You |
| `tokenSecretKmsKeyId` | the AWS managed key | The KMS key for a new token secret | You |
| `availabilityDefault` | `workday` | `workday`, `on-demand` or `reserved` | `pai edh init`, you |
| `workdayWindow` | `08:00-19:00` | The Monday to Friday window. It cannot cross midnight | You |
| `scheduleTimezone` | `UTC` | EDH's schedule time zone. Change it only if EDH's setup did | You |
| `softwareStackId` | empty | The stack for new desktops ([rules](#which-software-stack-a-new-desktop-gets)) | You |
| `instanceType` | `g6e.4xlarge` | The default desktop size, with one GPU | You |
| `fallbackInstanceTypes` | `["g6e.8xlarge"]` | Sizes to try in order when AWS has no capacity | You |
| `project` | `pai` | The EDH desktop project | `pai edh init`, `pai config set` |
| `reserved` | `{}` | The reservation for reserved desktops: id, subnet, size and end date ([shape](#reserved-desktops)) | You, from the `reserved_desktop_settings` output of `edh-on-aws/infra` |
| `batch` | `{}` | `defaultQueue`, `namePrefix` (`pai-`) and `logGroup` | `pai edh init --refresh` |
| `runs` | absent | Optional. The buckets of run records, outputs and kept models (`pai edh runs keep`), `outputsExpireDays` (14) and `localDir` (`~/pai-runs`) | `pai edh init --refresh`, you |
| `catalog` | absent | `lock`, `overlays`, `required`, `skipped`, and `project`: the PAI Toolchain's `project_name` (`physical-ai`) | You, `pai edh init --refresh` |
| `eks` | absent | Your EKS connections and their job profiles. EKS runs need it | `pai edh init --refresh` |
| `desktopInstallDiskGb` | 200 | The root volume in GiB of `pai edh desktop create --install` | You |
| `desktopSoftwareParameter` | `/physical-ai/edh/desktop-software` | The settings parameter of the PAI Toolchain's install scripts | You |
| `imageBakeProject` | the project that the image scripts accept, else `pai-image-bake` | The EDH project of the image builders | You |
| `clusters` | absent | Overrides per cluster id, with any key above | You |

Two keys name a project. `edh.project` is the EDH desktop project, and `edh.catalog.project` is the PAI Toolchain's
`project_name`. `pai edh admin catalog images` reads neither, so pass `--project-name <project name>` there.

## Environment variables

- `PAI_EDH_CLUSTER`, `PAI_EDH_ENDPOINT`, `PAI_EDH_USER`, `PAI_EDH_TLS_PIN_SHA256` and `PAI_EDH_CA_BUNDLE` override
  the matching `edh` keys.
- `PAI_EDH_TOKEN`, together with `PAI_EDH_USER`, passes a token for CI or scripts. The CLI uses it before any stored
  token, and never stores or renews it.
- `PAI_EDH_OUTPUT=json` gives JSON output for every command, like `pai edh --json`.
- `PAI_EDH_STATE_DIR` is where the CLI keeps its owner-only state. The default is `~/.config/pai/edh`.
- `PAI_EDH_CATALOG_LOCK` and `PAI_EDH_CATALOG_OVERLAYS` override `edh.catalog.lock` and `edh.catalog.overlays`.
  Separate overlays with `:`, or with `;` on Windows.
- `PAI_EDH_DESKTOP_SOFTWARE_PARAMETER` overrides `edh.desktopSoftwareParameter`.
- `PAI_EDH_DCV_VIEWER`, `PAI_EDH_DCV_HOST` and `PAI_EDH_DCV_HANDOFF_SECONDS` serve `pai edh desktop connect`, which
  has not run live. They set the viewer, a host for the `.dcv` file, and the seconds until the CLI deletes that file
  (default 15).
- `PAI_EDH_DEBUG=1` shows why a `pai edh` command module was skipped.

No setting or variable turns TLS verification off. Jobs get variables of their own, such as `PAI_RUN_ID`, described
with the [run recorder](../../catalog/job-layer/README.md).

## Desktop availability, stacks and capacity fallback

This part covers how a desktop gets its stack, its size and its availability. None of it has run live yet:
`pai edh desktop create`, `start`, `schedule` and `resize` have not run against EDH.

`pai edh doctor` checks these keys (`cfg.availability`) and fails when:

- `edh.availabilityDefault` is not `workday`, `on-demand` or `reserved`;
- `edh.workdayWindow` does not start before it stops within one day, because EDH has no overnight windows;
- `edh.reserved` lacks the reservation id, the subnet id or the size, or its end date is invalid or past. The
  `reserved` default needs this block.

### Which software stack a new desktop gets

A software stack is the OS image a desktop starts from. Without `--stack`, `pai edh desktop create` takes the first
of these:

1. `edh.softwareStackId`, when it is set;
2. the one stack you may use that fits the instance type and the project;
3. else the one `pai-*` GPU stack among them: Ubuntu 24.04 x86_64, and not a `-candidate` test stack;
4. else EDH's default Ubuntu 24.04 x86_64 stack.

With several such `pai-*` GPU stacks, the CLI asks for `--stack`, and `pai config set edh.softwareStackId <stack id>`
sets a default. EDH manages the NVIDIA GRID driver on every desktop; the PAI Toolchain never installs one.

### GPU sizes

A VDI profile is EDH's list of the sizes a stack allows. EDH's default profile allows the `g7`, `g7e`, `g6e` and
`g6` families. `pai edh desktop create` and `resize` accept only sizes with at most one GPU, because EDH never stops
a multi-GPU desktop for idleness.

An EDH admin can add a GPU stack for the PAI Toolchain with the profile `pai-gpu`, using
`pai edh admin stack create`, which has not run live. The profile lists the single-GPU sizes of `g6e` and `g7`, and
adds multi-GPU sizes only with `--multi-gpu`.

### The three availability options

A stopped GPU instance gives its capacity back, so at peak demand it may not start again. Each desktop chooses how
firmly it holds its GPU.

**Workday hold** is the default. From Monday to Friday, EDH starts the desktop in the window, by default 08:00-19:00
UTC, and keeps it up. Afterwards it stops once idle. You pay for the window on every weekday, used or not: about 231
hours a month for 08:00-19:00, as an estimate. The start that can fail is the morning one.

<!-- screenshot: configuration-desktop-schedule.png -->

*Screenshot to come: the EDH portal's schedule window for one desktop, Monday to Friday 08:00 to 19:00 and the weekend off.*

**On-demand** starts the desktop only when you ask. EDH stops it once idle, at the earliest 2 hours after the start.
You pay for the hours it runs, at least about 2 hours per start. Every start can fail.

**Reserved** starts the desktop into a capacity reservation that the PAI Toolchain owns. EDH stops it once idle, and
the next start takes a free seat. You pay for the reservation around the clock, 730 hours a month, used or not. A
start fails only when the reservation has ended or has no free seat.

Idle means no DCV connection, CPU under 15% and GPU under 10%. Close Isaac Sim before you disconnect, or the desktop
keeps running. If you stop a workday-hold desktop by hand inside the window, EDH starts it again after about 2 hours.
On weekends, EDH does not start it. Windows use cluster time (`edh.scheduleTimezone`) and cannot cross midnight. A
stopped desktop still pays for its disk.

To change a desktop's schedule, use `pai edh desktop schedule`. Each command asks before it changes the schedule in
EDH, and `pai edh desktop schedule <desktop>` alone shows the current one. To move the window:

```bash
pai edh desktop schedule <desktop> --window 07:00-18:00
```

To switch the desktop to on-demand:

```bash
pai edh desktop schedule <desktop> on-demand
```

### Reserved desktops

A capacity reservation is capacity that AWS holds for you and bills around the clock. The PAI Toolchain's Terraform
creates it, or tags one that you made. To use it for desktops, copy its settings into `config.json`, then create the
desktop.

1. Print the settings of your reservations. The output holds one `edh.reserved` block per reservation. For a
   reservation that you made, `pai edh admin bundle verify --aws` prints the block.

   ```bash
   terraform -chdir=edh-on-aws/infra output reserved_desktop_settings
   ```

2. Copy one block into the `edh` block of `config.json`. It has this shape, and `endsAt` is optional, in ISO 8601
   UTC:

   ```json
   "reserved": {
     "capacityReservationId": "cr-example",
     "subnetId": "subnet-example",
     "instanceType": "g6e.4xlarge",
     "endsAt": "2027-06-30T18:00:00Z"
   }
   ```

3. Create the desktop. Before a reserved create, the CLI shows the free seats, with your AWS credentials.

   ```bash
   pai edh desktop create --name <desktop> --availability reserved
   ```

Seats are shared, because any EDH user can name a reservation by its id. Keep your reserved desktops at or below its
instance count. EDH keeps no record of reserved desktops, so the CLI remembers them on the computer that created
them.

The CLI warns a week before the end date. What to do then is in
[reserved desktops and their reservations](operations.md#reserved-desktops-and-their-reservations).

### Capacity fallback

Capacity fallback means trying the next size when AWS has no capacity for yours. When EDH refuses a start for that
reason, `pai edh desktop start` offers the next size in `edh.instanceType` followed by `edh.fallbackInstanceTypes`.
That size must be in the desktop's profile and have one GPU. After you confirm, the CLI resizes the stopped desktop
and tries the start once more. `--no-fallback` turns the offer off.

The CLI never moves a desktop to another Availability Zone, and never resizes a reserved desktop. It counts a desktop
as reserved when this computer recorded it, when AWS refused its start for the reservation, or when EC2 reports it
pinned. When the CLI cannot tell, it does not resize a desktop of the reservation's size either.

### Prices before you confirm

`pai edh desktop create` and `start`, `pai edh run` and `pai edh batch submit` show the On-Demand Linux list price
per hour. `create` adds the monthly estimate for workday hold, and `pai edh run` the expected and the maximum cost.

The price comes from the AWS Price List API with your AWS credentials, else from EDH's pricing endpoint. Without
either, the command warns and goes on. List prices are before discounts, storage and data transfer.
