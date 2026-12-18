# User guide: GPU desktops and training on EDH

This guide is for engineers who use the Physical AI Toolchain (PAI) on an EDH cluster. An EDH administrator gives
you an account; everything else you do yourself with `pai edh` commands. New here? Start with
[onboarding.md](onboarding.md): it gets you from "I have an account" to a running desktop. Training and evaluation
jobs have their own guide: [Run PAI training through EDH](training-jobs.md).

## 1. Install the CLI

| Where you work | What to do |
|---|---|
| On an EDH desktop | `module load pai` (or `. /apps/pai/current/activate`), where your team installed it. The cluster's portal URL, cluster id and certificate pin come with it. |
| On your laptop | Clone this repository and run `pip install -e .` (Python 3.10 or later). |

## 2. Sign in once

Change your initial password at the first portal sign-in (My Account, Change my password), then run the command from
the next steps you received with your account:

```bash
pai edh login --user alice --endpoint https://edh.example.com --cluster-id edh-team1 --tls-pin <sha256>
```

When your team's settings are in the team's fork (`pai edh init`), or on an EDH desktop after `module load pai`,
`pai edh login --user alice` is enough. `login` asks for your EDH password, sends it once over a verified TLS
connection, and receives a scoped API token in return, in one call. The password is never stored
or logged. The token is kept in AWS Secrets Manager when you have AWS credentials (so your other machines find it
too), otherwise in your OS keychain, otherwise in an owner-only file. It is valid for 30 days and renewed
automatically while you use the CLI. `login` remembers your user, the portal, the cluster and the pin, so a later
sign-in is just `pai edh login` and no other command needs a setting. On a second computer, run the same line: with
your AWS credentials it finds the token in Secrets Manager and needs no password. With AWS credentials, `login` also
checks that the portal URL is one EDH records for the cluster, and refuses a look-alike before sending anything.

| Command | What it does |
|---|---|
| `pai edh whoami` | Your user, cluster and token (hint and expiry only) |
| `pai edh token list` | Your active tokens; `*` marks the one this machine uses |
| `pai edh token renew` | Renew now (the CLI also does it by itself) |
| `pai edh logout` | Revoke the token and delete it |
| `pai edh login --token-stdin` | For SSO or MFA clusters: paste a token you created on the portal page **My API Tokens** with the scope that `pai edh token scope` prints |

For CI, store a token and the user name as `PAI_EDH_TOKEN` and `PAI_EDH_USER` in your CI secret store. The CLI uses
them as they are and never writes or renews them.

## 3. Check your setup

```bash
pai edh doctor            # endpoint, TLS, token, scope, stacks, budget, desktops, Batch
pai edh doctor --aws      # also the AWS side, with your AWS credentials
```

The doctor only reads. Every failing check prints its fix. `--json` gives one machine-readable document; the exit
code is 9 when a check fails.

## 4. Desktops

```bash
pai edh desktop create isaac01 --install         # a GPU desktop (workday availability) with the PAI software
pai edh desktop create --name isaac02 --wait     # just the desktop, on EDH's default stack
pai edh desktop connect isaac01                  # opens the Amazon DCV client
pai edh desktop list
pai edh desktop show isaac01
pai edh desktop stop isaac01                     # your files stay
pai edh desktop start isaac01 --wait
pai edh desktop delete isaac01                   # your home directory stays
```

Names are 1 to 32 letters or digits. EDH allows 4 Linux desktops per user. `create` picks the software stack by
itself: the one your EDH projects allow for the instance type; else the one PAI GPU stack your team offers; else
EDH's default Ubuntu 24.04 x86_64 stack. With several PAI GPU stacks it lists them and asks for `--stack` (or set
it once with `pai config set edh.softwareStackId <id>`). GPU desktops are always Ubuntu 24.04 x86_64; EDH installs
the NVIDIA driver itself. The default type is `g6e.4xlarge`; the `g7` sizes are just as welcome where your stack's
profile allows them (`pai edh doctor` lists the single-GPU `g6e` and `g7` sizes).

### Availability

| Option | Choose it when | How |
|---|---|---|
| Workday hold (default) | You work on the desktop every workday | `create --name NAME` |
| On-demand | You use it now and then | `create --name NAME --availability on-demand` |
| Reserved | A start must never fail for lack of capacity | `create --name NAME --availability reserved` (needs the team's `edh.reserved` settings) |

Workday hold keeps the desktop running Monday to Friday inside the window (08:00-19:00 UTC unless your team set
`edh.workdayWindow`); EDH starts it in the morning, also after you stopped it by hand, and stops it when idle after
the window. Change it at any time:

```bash
pai edh desktop schedule isaac01                         # show the schedule
pai edh desktop schedule isaac01 --window 07:00-18:00    # workday with another window (cluster time)
pai edh desktop schedule isaac01 on-demand               # never start automatically
```

When AWS has no capacity for your instance type, `pai edh desktop start` offers to resize the stopped desktop to the
next type your team allows (`edh.fallbackInstanceTypes`) and tries once more; `--no-fallback` turns that off. You can
also resize a stopped desktop yourself: `pai edh desktop resize isaac01 --instance-type g6e.8xlarge`. Reserved
desktops are never resized: neither those this computer recorded, nor those whose start AWS refused for the
reservation's capacity, nor those that EC2 reports as pinned to a reservation (read with your AWS credentials, when
you have them). A desktop with the reservation's instance type that none of these settles is not resized
automatically either; resize it yourself if you know it is not reserved. The CLI warns a week before the team's
reservation ends.

Before a reserved create, the CLI shows how many seats of the reservation are in use (from AWS, with your AWS
credentials) and warns when none is free or when this computer already records as many reserved desktops as the
reservation has seats. Without AWS credentials it shows only the reserved desktops this computer records: EDH keeps
no per-desktop record, and other users may name the same reservation.

### Cost habits

- Close Isaac Sim before you disconnect: a desktop that uses the GPU at 10 % or more is never stopped for idleness.
- Stop desktops you are not using, and delete the ones you no longer need. A stopped desktop still pays for its
  disk; your home directory stays when you delete a desktop.
- When the project's budget is used up, EDH refuses new desktops; `pai edh doctor` shows the budget's use.
- `desktop create` and `start` show the hourly On-Demand list price (and the monthly estimate for workday hold):
  from the AWS Price List API with your AWS credentials, else from EDH's pricing endpoint with your token. When
  neither answers, they warn and continue.

### Connecting

`pai edh desktop connect` downloads a short-lived connection file, writes it readable by you only, opens it in the
DCV client and deletes it. The DCV gateway has a certificate of its own, which neither the portal pin nor the portal
certificate covers. With `--cert-policy ask-user` (the default) the DCV client asks you before it accepts a gateway
certificate that your computer does not trust; EDH publishes no reference fingerprint to compare it with, so prefer a
gateway certificate that your DCV client trusts (ask an EDH administrator) and `--cert-policy strict`, which refuses
any other. `--portal` prints the portal URL instead. The CLI never prints connection credentials.

### Sharing a desktop

```bash
pai edh share grant isaac01 --to asmith                              # View Only for 1 hour
pai edh share grant isaac01 --to asmith --profile collaborate --for 2h
pai edh share list                                                   # your shares and shares you received
pai edh share revoke <share-id>
```

The CLI shares only desktops from your own list. EDH 26.11.0 accepts creating, revoking or linking a share only from a
signed-in portal session, not from an API token. So `grant`, `revoke` and `link` ask for your EDH password once, sign
in to the portal for that one change and sign out again; the password and the session are not kept. `--portal` opens
the portal's desktop page instead, where you use **Share** (or **Shared with me**). Listing shares and profiles works
with your token alone. Share with **View Only** for reviews, and revoke shares you no longer need.

## 5. Software on your desktop

EDH's default Ubuntu 24.04 stack brings the desktop, the GPU driver (EDH installs it) and DCV. The PAI software
(Isaac Sim, Isaac Lab, rootless containers with the NVIDIA Container Toolkit, the pai CLI) you install yourself,
with PAI's SSM documents and your own AWS identity:

```bash
pai edh desktop create isaac01 --install                 # create, wait for EDH's own setup, then install
pai edh desktop install isaac01                          # install, or update what changed, on an existing desktop
pai edh desktop install isaac01 --addons ros2,docker     # add-ons after the setup, one at a time
pai edh desktop install isaac01 --status --follow        # what is installed and what runs now
pai edh desktop install isaac01 --logs --step isaacsim   # a step's log
pai edh desktop install isaac01 --cancel                 # stop the running (or queued) PAI job
pai edh desktop install isaac01 --remove-addon ros2
pai edh desktop install                                  # on the desktop itself
```

- `create --install` waits for the new desktop and for EDH's own setup (often 15 to 45 minutes), then installs; its
  disk defaults to 200 GiB (`edh.desktopInstallDiskGb`), at least the stack's own size. `install` takes `--stages`
  (base, isaacsim, isaaclab, containers, pai), `--repair` (run the stages fully again), `--smoke --accept-eula`
  (start Isaac Sim headless and train a few iterations; the licence is accepted for that process only), `--start`
  (start a stopped desktop first), `--dry-run` (check and plan; only the read-only status document is sent),
  `--no-wait` (send the setup and return; add-ons later) and `--timeout 3h` (stop watching; the run continues).
- It needs **your own AWS identity**: an IAM Identity Center profile with the PAI desktop user policy (the one-time
  setup's step `OP-A1`). The desktop's shared instance role is refused; with only that role, `--status` reads the
  desktop's local snapshot.
- Re-running updates only the stages whose revision changed. Ctrl-C detaches and never cancels. The documents never
  install a GPU driver, change the kernel or reboot the desktop: when EDH's bootstrap did not finish or its driver is
  missing, they stop with a clear message.
- Sign out of AWS (`aws sso logout`) before you share a desktop in Collaborate mode.

| Exit | Meaning |
|---|---|
| 0 | Installed (or already up to date) |
| 1 | Cancelled, or you detached |
| 2 | Invalid flags, or a desktop that is not a PAI target (not Ubuntu 24.04 x86_64, another cluster) |
| 3 | EDH token, AWS identity, or the desktop's shared role |
| 4 | Not your desktop, or the PAI desktop software is not deployed |
| 5 | A stage failed (the reason and the log tail are shown) |
| 6 | EDH's setup, a step's time limit or the watch limit |
| 7 | Throttling or network |
| 8 | The desktop's state: stopped, agent offline, or busy with another PAI job |
| 9 | The final verification failed |

## 6. Training through EDH

You run PAI training and evaluation through EDH's front doors with your EDH sign-in; no AWS credentials are needed.
EDH records you as the owner of every job and shows you only your own jobs. The catalog commands are the everyday
way ([training-jobs.md](training-jobs.md)):

```bash
pai edh catalog                        # what you can run here
pai edh run gpu-check --watch          # a first job
pai edh run isaac-lab-ppo --preset full --watch
pai edh runs list
```

`pai edh batch` (raw job definitions) and `pai edh eks` (raw EKS jobs) remain for everything outside the catalog:

```bash
pai edh batch definitions                                  # what you may submit
pai edh batch submit --definition pai-dev-gpu-check        # latest ACTIVE revision
pai edh batch logs <job-id> --follow                       # needs AWS credentials (CloudWatch Logs)
pai edh eks clusters
```

Override environment variables with `--env NAME=VALUE`, but never pass secrets that way: environment values are
visible in the job description, and the CLI refuses values that look like secrets. For the catalog's definitions
(those with `PAI_CATALOG`), `pai edh batch submit --command` is refused unless the entry allows a command override,
`CHECKPOINT_PREFIX` must start with `edh-runs/<entry>/`, and the entry's settings are its documented environment
names. `pai edh batch list --watch` and `logs --follow` exit 130 on Ctrl-C, and `logs --follow` exits 10 when the
job failed. On an EDH desktop, your AWS identity is the desktop's shared role, not you: submit training through
the front doors.

## 7. Containers on EDH desktops

| Task | Command |
|---|---|
| The PAI CLI and Python environments | `module load pai` (list versions with `module avail pai`), or the pai CLI that `pai edh desktop install` installed |
| Sign the container runtime in to the PAI registry (12 hours) | `pai edh container login` |
| Pull a PAI container image from Amazon ECR (pinned by digest) | `pai edh container pull gr00t-training:latest` |
| Run a command in it, with the GPUs when the desktop has them | `pai edh container run gr00t-training -- nvidia-smi` |
| See the PAI images on this desktop | `pai edh container list` |
| Check the desktop's container setup (runtime, storage, GPUs, CDI, AWS access) | `pai edh container check` |

Containers run with rootless Podman (or Docker) and reach the GPUs through the NVIDIA Container Toolkit's CDI
specification; see [`containers/README.md`](../containers/README.md) for what a desktop needs.

## 8. Scripts and agents

Every command takes `--json` (or set `PAI_EDH_OUTPUT=json`) and then prints exactly one JSON document with the
envelope `pai.edh/v1`. Commands that would ask for a confirmation need `--yes` when there is no terminal.

| Exit code | Meaning |
|---|---|
| 0 | Success, including no-ops (already running, already stopped) |
| 1 | You declined a confirmation |
| 2 | Invalid flags or a refusal by the CLI (for example a missing `--yes`) |
| 3 | Not signed in; token expired, revoked or out of scope; feature not enabled for you |
| 4 | Desktop, job, stack, queue or definition not found or not visible |
| 5 | EDH error, including insufficient capacity |
| 6 | Timeout |
| 7 | Network or TLS verification failure |
| 8 | The desktop's state forbids the call; duplicate name; limits |
| 9 | `pai edh doctor` found a failing check |
| 10 | A followed run, job or pipeline step failed (`pai edh run --watch`, `runs watch`, `batch logs --follow`) |
| 130 | Ctrl-C while following a run; nothing was cancelled |

## 9. When something goes wrong

| You see | Do this |
|---|---|
| `TLS verification failed` or a pin mismatch | The portal certificate changed: get the current pin from your team's settings (`pai edh init` writes it) or an EDH administrator, and sign in again: `pai edh login --tls-pin <sha256>` |
| Connection timeouts | Check your VPN; ask an EDH administrator whether your network is on EDH's client allow-list; `pai edh doctor --aws` shows whether VPC Block Public Access blocks the portal |
| `not logged in`, HTTP 401 | `pai edh login`; if your token lives in Secrets Manager, refresh your AWS sign-in first |
| `Feature not available` on `batch` commands | Ask an EDH administrator to add you to the Batch allow-list |
| `pai edh desktop install` says the software is not deployed | Ask the PAI administrator (`enable_desktop_software` in `edh-on-aws/infra`) |
| `pai edh desktop install` refuses the shared role | Sign in with your own AWS identity (IAM Identity Center); on the desktop, `--status` still works |
| A catalog entry is `not-deployed` | `pai edh catalog` shows why and who fixes it ([training-jobs.md](training-jobs.md#troubleshooting)) |
| A start fails for insufficient capacity | Accept the offered fallback type, try again later, or ask for a reserved desktop |
| Something else | `pai edh doctor`, then send its `--json` output (it contains no secrets) to your PAI administrator |

More in the [README's troubleshooting table](../README.md#troubleshooting).
