# Settings and choices (reference)

Status (2026-12-21): [partly tested live](../../README.md#validation-status). Signing in, `pai config set` and the
price lines of `pai edh run` are tested live. `pai edh init` (apart from one `--refresh`) and the desktop commands on
this page are not.

## What you get

The decisions to make before the setup, where pai reads each setting, and the rules behind GPU desktops. You rarely
need this page: after one `pai edh login`, pai remembers your cluster, portal, user name and certificate pin.

## Values to decide before the setup

Decide these before [the setup](../one-time-setup.md). pai and Terraform read everything else from EDH's own record
of the cluster. Working alone, you make every decision yourself.

| Decision | Options | Start with | Where you set it |
|---|---|---|---|
| EDH cluster and Region | PAI must use EDH's AWS account and Region | Your EDH 26.11.x cluster | `edh_cluster_id`, `aws_region` |
| PAI's network | Inside EDH's network, or a separate PAI network with peering (not tested live) | Inside EDH's network (tested live) | `edh_topology` |
| PAI address range | A free /16 to /24 range that overlaps nothing in EDH's network. 10.0.0.0/16, 10.1.0.0/16 and 100.64.0.0/16 are refused | A free /16 | `pai_secondary_cidr` |
| Install identity | The AWS identity that sends PAI's install scripts to desktops. Never the one that applies Terraform | An IAM Identity Center permission set | Runbook step OP-A1 |
| Who may install where | Every desktop of the cluster, or only each user's own (needs IAM Identity Center, not tested live) | Every desktop | `desktop_owner_principal_tag` |
| EDH desktop project | The EDH project your desktops are billed to. It is not the PAI `project_name` | `pai` | `desktop_project`, `edh.project` |
| Desktop size | One single-GPU size, plus sizes to try when AWS has no capacity | `g6e.4xlarge`, then `g6e.8xlarge` | `edh.instanceType`, `edh.fallbackInstanceTypes` |
| Availability | [Workday hold, on-demand or reserved](#the-three-availability-options) | Workday hold | `edh.availabilityDefault` |
| Reserved desktops | None, or capacity reservations that PAI owns, billed around the clock | None | `capacity_reservations` |
| Training | AWS Batch queues for the deployed components, plus EKS if you want it ([run on EKS](../run-on-eks.md)) | Isaac Lab on AWS Batch | `enable_batch_front_door`, `catalog_enabled` |
| Desktop software | On or off. The site file holds the pai CLI commit, the portal URL and its pin | On | `enable_desktop_software`, the site file |
| Desktop extras | Containers, and a shared `/apps` copy of pai (both not tested live) | Off | `enable_desktop_containers` |
| Budgets | A monthly desktop budget, an optional training budget, and alert emails | A desktop budget with alerts | `desktop_budget_limit_usd`, `budget_alert_emails` |
| Quotas | G and VT On-Demand vCPUs for desktops plus training | Your desktop plus one job | Service Quotas |
| Portal certificate | EDH's self-signed one with a pin, a private CA, or a trusted one ([trust modes](security.md#certificate-trust-and-pins)) | The pin (tested live) | `--tls-pin`, the site file |

Names such as `edh_topology` are variables of `edh-on-aws/infra`. Names that start with `edh.` are keys of
`config.json`. The site file is your desktop-software settings file, kept outside the repository.

## Where pai finds its settings, and which one wins

pai takes each setting from the first place that sets it:

1. A command-line flag, such as `pai edh --cluster-id <cluster_id>`.
2. An environment variable, such as `PAI_EDH_CLUSTER`.
3. The `edh` block of `config.json` in your clone, including its `edh.clusters` overrides.
4. What your last `pai edh login` on this computer remembered: cluster id, portal, user name and pin.
5. On a PAI desktop, `/etc/pai/config.json`, which the desktop install writes from your site file.

The Region is the exception: `edh.region` in `config.json` wins over the environment. Without it, pai uses
`AWS_DEFAULT_REGION`, then `aws.region`, then your AWS profile's Region. The committed `config.json` sets
`aws.region` to `us-east-2` for the rest of PAI. So when EDH runs in another Region, set `edh.region` or
`AWS_DEFAULT_REGION`.

pai trusts `/etc/pai/config.json` only when root owns it and its folder, and nobody else can write them. It reads
only `clusterId`, `endpoint`, `tlsPinSha256`, `caBundle` and `region`, and only for its own cluster and portal. One
invalid value drops the whole file.

To change a key of `config.json`, use `pai config set`, then check the result:

```bash
pai config set edh.project <project>   # tested live
pai edh doctor                         # tested live
```

`pai config set` writes the value into `config.json` in your clone. For a list, separate the values with commas. In
the live newcomer test, `pai edh doctor` took 3 s and found no failure. Keep such edits out of a public repository.

## Write the team settings once: `pai edh init` (not tested live)

Skip this when you work alone: `pai edh login` remembers what your computer needs. A team runs `pai edh init` once,
so every clone of its fork signs in with `pai edh login --user <you>` and nothing else.

`pai edh init` reads EDH's record of the cluster with your AWS credentials, read only. It verifies the portal,
prints the change as a diff, and writes only the team keys of the `edh` block. It never writes a token, a password,
a user name or an AWS profile.

```bash
# not tested live
pai edh init --cluster-id <cluster_id> --tls-pin-from-acm <certificate-arn> --project <project> --dry-run
pai edh init --cluster-id <cluster_id> --tls-pin-from-acm <certificate-arn> --project <project>
```

`--dry-run` prints the change and writes nothing. In place of `--tls-pin-from-acm`, pass `--tls-pin-sha256 <sha256>`
for a pin you already have, `--ca-bundle <file>` for a private CA, or nothing for a trusted certificate. Without AWS
credentials, add `--endpoint <portal URL> --no-discover`, and pin with `--tls-pin-sha256`.

`--refresh` also writes what you deployed: `edh.batch`, `edh.runs`, `edh.catalog` and `edh.eks`. It needs your AWS
credentials, and you run it again after each change of the deployment. EKS runs need `edh.eks`; Batch runs do not
need `edh.runs`.

`pai edh init --refresh` ran live once, on 2026-12-21, and recorded the EKS connection. Every other use of
`pai edh init` is not tested live.

Commit the block to your team's own fork only, never to a public repository. In the fork, the public hygiene test
fails once the block holds team values, so deselect it there:

```bash
pytest --deselect tests/test_edh_hygiene.py::test_the_committed_edh_block_holds_no_identifying_value   # not tested live
```

`pai edh doctor` checks the block (`cfg.team`), and `pai edh doctor --aws` compares it with EDH's record
(`edh.team`). Run init again after an EDH upgrade or a new portal certificate.

## Every edh setting

The keys sit in the `edh` block of [`config.json`](../../../config.json), in camelCase or snake_case. The default is
the committed value, or the built-in one when a key is absent. Keep personal values, such as your user name and AWS
profile, out of committed files.

| Key (`edh.`) | Default | What it sets | Set by | Variable |
|---|---|---|---|---|
| `clusterId` | empty | The EDH cluster id: `edh-` plus letters or digits | `pai edh init` | `PAI_EDH_CLUSTER` |
| `endpoint` | empty | The portal URL, `https://host[:port]` only | `pai edh init` | `PAI_EDH_ENDPOINT` |
| `user` | empty | Your EDH user name. Personal: leave it empty and let `pai edh login` remember it | You | `PAI_EDH_USER` |
| `tlsPinSha256` | empty | The pin of EDH's self-signed portal certificate | `pai edh init` | `PAI_EDH_TLS_PIN_SHA256` |
| `caBundle` | empty | The PEM file of a private CA; a relative path starts at the folder of `config.json` | `pai edh init` | `PAI_EDH_CA_BUNDLE` |
| `region` | empty | The AWS Region of EDH and of your token secret | `pai edh init`, you | — |
| `tlsCertAcmArn`, `version`, `vpcId` | empty | Where the pin came from, the EDH release and EDH's network, for checks | `pai edh init` | — |
| `desktopSubnets` | empty | EDH's private subnets and their zones, for reserved desktops | `pai edh init` | — |
| `awsProfile` | empty: the default chain | The AWS profile that pai uses (personal) | You | — |
| `tokenSecretId` | `physical-ai/edh/<cluster_id>/<user>` | The Secrets Manager secret of your token | You | — |
| `tokenSecretKmsKeyId` | the AWS managed key | The KMS key for a new token secret | You | — |
| `availabilityDefault` | `workday` | `workday`, `on-demand` or `reserved` | `pai edh init`, you | — |
| `workdayWindow` | `08:00-19:00` | The Monday to Friday window; it cannot cross midnight | You | — |
| `scheduleTimezone` | `UTC` | EDH's schedule time zone; change it only if EDH's setup did | You | — |
| `softwareStackId` | empty | The stack for new desktops ([rules](#which-software-stack-a-new-desktop-gets)) | You | — |
| `instanceType` | `g6e.4xlarge` | The default desktop size, with one GPU | You | — |
| `fallbackInstanceTypes` | `["g6e.8xlarge"]` | Sizes to try in order when AWS has no capacity | You | — |
| `project` | `pai` | The EDH desktop project | `pai edh init`, `pai config set` | — |
| `reserved` | `{}` | The reservation for reserved desktops: id, subnet, size and end date ([shape](#reserved-desktops)) | You, from the `reserved_desktop_settings` output of `edh-on-aws/infra` | — |
| `batch` | `{}` | `defaultQueue`, `namePrefix` (`pai-`) and `logGroup` | `pai edh init --refresh` | — |
| `runs` | absent | The buckets of run records, outputs and kept models (`pai edh runs keep`), `outputsExpireDays` (14) and `localDir` (`~/pai-runs`). Optional | `pai edh init --refresh`, you | — |
| `catalog` | absent | `lock`, `overlays`, `required`, `skipped`, and `project`: the PAI `project_name` (`physical-ai`) | You, `pai edh init --refresh` | `PAI_EDH_CATALOG_LOCK`, `PAI_EDH_CATALOG_OVERLAYS` |
| `eks` | absent | Your EKS connections and their job profiles; EKS runs need it | `pai edh init --refresh` | — |
| `desktopInstallDiskGb` | 200 | The root volume in GiB of `pai edh desktop create --install` | You | — |
| `desktopSoftwareParameter` | `/physical-ai/edh/desktop-software` | The settings parameter of PAI's install scripts | You | `PAI_EDH_DESKTOP_SOFTWARE_PARAMETER` |
| `imageBakeProject` | The project that PAI's image scripts accept, else `pai-image-bake` | The EDH project of the image builders | You | — |
| `clusters` | absent | Overrides per cluster id, with any key above | You | — |

`pai edh login` never writes `config.json`. It remembers your cluster id, portal, user name and pin outside the
repository, as step 4 of the order above.

Two keys name a project. `edh.project` is the EDH desktop project; `edh.catalog.project` is the PAI `project_name`.
`pai edh admin catalog images` reads neither: pass `--project-name <project_name>` there.

## Environment variables

| Variable | What it does |
|---|---|
| `PAI_EDH_CLUSTER`, `PAI_EDH_ENDPOINT`, `PAI_EDH_USER`, `PAI_EDH_TLS_PIN_SHA256`, `PAI_EDH_CA_BUNDLE` | Override the matching `edh` key |
| `PAI_EDH_TOKEN` with `PAI_EDH_USER` | A token for CI or scripts. pai uses it before any stored token, and never stores or renews it |
| `PAI_EDH_OUTPUT=json` | JSON output for every command, like `pai edh --json` |
| `PAI_EDH_STATE_DIR` | Where pai keeps its owner-only state (default `~/.config/pai/edh`) |
| `PAI_EDH_CATALOG_LOCK`, `PAI_EDH_CATALOG_OVERLAYS` | Override `edh.catalog.lock` and `edh.catalog.overlays`. Separate overlays with `:` (`;` on Windows) |
| `PAI_EDH_DESKTOP_SOFTWARE_PARAMETER` | Overrides `edh.desktopSoftwareParameter` |
| `PAI_EDH_DCV_VIEWER`, `PAI_EDH_DCV_HOST`, `PAI_EDH_DCV_HANDOFF_SECONDS` | For `pai edh desktop connect` (not tested live): the viewer, a host for the `.dcv` file, and seconds until pai deletes it (default 15) |
| `PAI_EDH_DEBUG=1` | Shows why a `pai edh` command module was skipped |

No setting or variable turns TLS verification off. Jobs get variables of their own, such as `PAI_RUN_ID`: see the
[run recorder](../../catalog/job-layer/README.md).

## Desktop availability, stacks and capacity fallback

Status: not tested live. The live test created its desktop in the EDH portal, so `pai edh desktop create`, `start`,
`schedule` and `resize` have not run against EDH yet.

`pai edh doctor` checks these keys (`cfg.availability`) and fails when:

- `edh.availabilityDefault` is not `workday`, `on-demand` or `reserved`;
- `edh.workdayWindow` does not start before it stops within one day, because EDH has no overnight windows;
- `edh.reserved` lacks the reservation id, the subnet id or the size, or its end date is invalid or past. The
  `reserved` default needs this block.

### Which software stack a new desktop gets

A software stack is the OS image a desktop starts from. Without `--stack`, `pai edh desktop create` takes, in order:

1. `edh.softwareStackId`, when it is set;
2. the one stack you may use that fits the instance type and the project;
3. else the one PAI GPU stack among them: named `pai-*`, Ubuntu 24.04 x86_64, and not a `-candidate` test stack;
4. else EDH's default Ubuntu 24.04 x86_64 stack.

With several PAI GPU stacks, pai asks for `--stack`; `pai config set edh.softwareStackId <id>` sets a default. EDH
manages the NVIDIA GRID driver on every desktop, and PAI never installs one.

### GPU sizes

- A VDI profile is EDH's list of the sizes a stack allows. EDH's default profile allows the `g7`, `g7e`, `g6e` and
  `g6` families.
- `pai edh desktop create` and `resize` accept only sizes with at most one GPU, because EDH never stops a multi-GPU
  desktop for idleness.
- An EDH admin can add a PAI GPU stack with the profile `pai-gpu` (`pai edh admin stack create`, not tested live).
  It lists the single-GPU sizes of `g6e` and `g7`, and adds multi-GPU sizes only with `--multi-gpu`.

### The three availability options

A stopped GPU instance gives its capacity back, so at peak demand it may not start again. Each desktop chooses how
firmly it holds its GPU:

| Option | What EDH does | What you pay | When a start can fail |
|---|---|---|---|
| Workday hold (default) | Monday to Friday, EDH starts it in the window (default 08:00-19:00 UTC) and keeps it up. Afterwards it stops once idle | The window on every weekday, used or not: about 231 hours a month for 08:00-19:00 (estimate) | The morning start |
| On-demand | It starts only when you ask. EDH stops it once idle, at the earliest 2 hours after the start | The hours it runs, at least about 2 hours per start | Every start |
| Reserved | It starts into a capacity reservation that PAI owns. EDH stops it once idle; the next start takes a free seat | The reservation, around the clock (730 hours a month), used or not | When the reservation ended or has no free seat |

- Idle means no DCV connection, CPU under 15% and GPU under 10%. Close Isaac Sim before you disconnect, or the
  desktop keeps running.
- If you stop a workday-hold desktop by hand inside the window, EDH starts it again after about 2 hours. On
  weekends, EDH does not start it.
- Windows use cluster time (`edh.scheduleTimezone`) and cannot cross midnight.
- A stopped desktop still pays for its disk.

<!-- screenshot: configuration-desktop-schedule.png -->
> **Screenshot to come:** The EDH portal's schedule window for one desktop: Monday to Friday 08:00 to 19:00, and the weekend off.

```bash
pai edh desktop schedule <desktop> --window 07:00-18:00   # not tested live
pai edh desktop schedule <desktop> on-demand              # not tested live
```

Each command asks before it changes the schedule in EDH. `pai edh desktop schedule <desktop>` alone shows it.

### Reserved desktops

A capacity reservation is capacity that AWS holds for you and bills around the clock. PAI's Terraform creates it, or
tags one that you made.

- `terraform -chdir=edh-on-aws/infra output reserved_desktop_settings` prints one `edh.reserved` block per
  reservation. Copy one into `config.json`. For a reservation that you made, `pai edh admin bundle verify --aws`
  prints the block.
- Seats are shared, because any EDH user can name a reservation by its id. Keep your reserved desktops at or below
  its instance count. Before a reserved create, pai shows the free seats, with your AWS credentials.
- EDH keeps no record of reserved desktops, so pai remembers them on the computer that created them.
- pai warns a week before the end date. What to do then is in
  [reserved desktops and their reservations](operations.md#reserved-desktops-and-their-reservations).

The block has this shape. `endsAt` is optional, in ISO 8601 UTC:

```json
"reserved": {
  "capacityReservationId": "cr-example",
  "subnetId": "subnet-example",
  "instanceType": "g6e.4xlarge",
  "endsAt": "2027-06-30T18:00:00Z"
}
```

```bash
pai edh desktop create --name <desktop> --availability reserved   # not tested live
```

### Capacity fallback

Capacity fallback means trying the next size when AWS has no capacity for yours. When EDH refuses a start for that
reason, `pai edh desktop start` offers the next size in `edh.instanceType` followed by `edh.fallbackInstanceTypes`.
That size must be in the desktop's profile and have one GPU. After you confirm, pai resizes the stopped desktop and
tries the start once more.

pai never moves a desktop to another Availability Zone, and never resizes a reserved desktop. It counts a desktop as
reserved when this computer recorded it, when AWS refused its start for the reservation, or when EC2 reports it
pinned. When pai cannot tell, a desktop of the reservation's size is not resized either. `--no-fallback` turns the
offer off.

### Prices before you confirm

`pai edh desktop create` and `start`, `pai edh run` and `pai edh batch submit` show the On-Demand Linux list price
per hour. `create` adds the monthly estimate for workday hold, and `pai edh run` the expected and the maximum cost
(tested live). The price comes from the AWS Price List API with your AWS credentials, else from EDH's pricing
endpoint; without either, the command warns and goes on. List prices are before discounts, storage and data
transfer.

## Next

- [Keep it running: updates, users and removal](operations.md)
- [Fix a problem](../troubleshooting.md)
- [Security and identities](security.md)
