# PAI desktop software: SSM Command documents for EDH GPU desktops

> Only want the software on your desktop? See [Get a GPU desktop with Isaac Sim and Isaac Lab](../docs/gpu-desktop.md).

Status (2026-12-21): [partly tested live](../README.md#validation-status).

- **Tested live:** rendering with `render.py --site`. On a G7 desktop, `pai edh desktop install <desktop>`: every
  stage, the verify step, the smoke test, `--dry-run`, and the hand-over of the Isaac Sim and Isaac Lab folders to
  the owner.
- **Not tested live:** the add-ons, `--cancel`, `--logs`, the private-fork archive, the Isaac Sim mirror, the image
  documents, and an install refused on another user's desktop.

What you get: the source of the install scripts that put Isaac Sim 6.2.0.0, Isaac Lab v3.0.0, rootless containers and
the `pai` CLI on an EDH GPU desktop. In the live test, the Isaac Sim stage took about 6 minutes, and a re-run that
changed nothing took under 2 minutes.

## How the install works

The install scripts are SSM Command documents: scripts that AWS Systems Manager (SSM) runs on a machine.

1. You render them from a site file: your desktop-software settings, kept outside the repository
   ([Rendering](#rendering)).
2. `edh-on-aws/infra` deploys them (`enable_desktop_software = true`).
3. `pai edh desktop install <desktop>` sends them from your computer, with your install identity: the AWS identity
   that holds the PAI install permission. It refuses the credentials of an EC2 instance role, because every desktop
   of the cluster shares that role.

No EDH administrator is needed after the one-time setup, and EDH's user data and bootstrap hooks are never used. SSM
Agent runs every step as root, and EDH users have no sudo. So the documents follow strict rules: see
[What the documents never do](#what-the-documents-never-do).

The `pai` stage also puts a `pai` CLI on the desktop, as a second copy. Your own computer stays the main place to run
`pai`. To update the desktop copy, see [Update the pai CLI on desktops](#update-the-pai-cli-on-desktops).

## Setup stages

| Stage | Runs | What it installs |
|---|---|---|
| `base` | when changed | Base packages, uv, the accounts `pai-installer` and `pai-smoke`, an upgrade deny list for kernel and driver |
| `owner` | every time | The owner's cache folder, subordinate IDs for rootless containers, `/etc/pai/config.json` |
| `isaacsim` | when changed | Isaac Sim 6.2.0.0 in `/opt/isaacsim/<version>`, with the launcher `isaacsim` |
| `isaaclab` | when changed | Isaac Lab v3.0.0 at its pinned commit, a venv on Kit's Python, the launchers `isaaclab`, `isaaclab-python`, `pai-isaaclab-workspace` |
| `containers` | when changed | Rootless Podman and the NVIDIA Container Toolkit with CDI, so containers see the GPU |
| `pai` | when changed | The `pai` CLI at the site file's commit, the shim `/usr/local/bin/pai`, an environment module |
| `owner-trees` | every time | Hands the current Isaac Sim and Isaac Lab trees to the desktop owner |

The versions come from [`versions.env`](versions.env). "When changed" means: the stage is skipped while its revision,
a hash of what it installs, is unchanged and a quick check passes. `--repair` runs the selected stages in full. A stage
that runs repairs only what is missing. `--stages` chooses among `base`, `isaacsim`, `isaaclab`, `containers` and
`pai`; the steps `owner` and `owner-trees` run on every install.

`pai edh desktop install <desktop> --smoke --accept-eula` adds a short self-test to the verify step. Isaac Sim starts
headless, and Isaac Lab trains `Isaac-Cartpole-Direct` for two iterations, as the account `pai-smoke`. The license is
accepted for those processes only, and the test needs an idle GPU.

## On the desktop

| Path | Owner and mode | Written by |
|---|---|---|
| The current `/opt/isaacsim/<version>` and `/opt/isaaclab/<version>-<rev>` trees | The desktop owner, not writable by others; root on an image builder or a bake desktop | the stages, then `s70-owner-trees` |
| `/opt/isaacsim`, `/opt/isaaclab`, `/opt/pai/cli/<commit>-<rev>` and their `current` links | root, read-only for users | the stages |
| `/usr/local/bin/{isaacsim,isaaclab,isaaclab-python,pai-isaaclab-workspace,pai,uv,uvx,pai-ros2-shell}` | root 0755 | the stages and add-ons |
| `/etc/profile.d/z50-pai-desktop.sh`, `z90-pai-modules.sh`, `/etc/pai/config.json`, `/etc/pai/containers/storage.conf` | root 0644 | `base`, `pai`, `owner`, `containers` |
| `/var/lib/pai-desktop/` (markers, lease, runs, runtime library) | root 0700 | every step |
| `/var/lib/pai-desktop-public/status.json` | root 0644 | every finish step, for users without AWS credentials |
| `/var/log/pai-desktop/runs/<run>/<step>.log` and `/var/log/pai-desktop/events.jsonl` | root 0600 | every step |
| `/var/cache/pai/<owner>/` | owner 0700 | the owner's tools: caches, container storage |

**The desktop owner has full control of their desktop**, by design. The current Isaac Sim and Isaac Lab trees are the
owner's, because Kit and Isaac Lab keep data and settings in them. Later installs run code from those trees and change
files in them as root, so the owner can influence root on that desktop. Treat each desktop owner as the administrator
of that desktop. `/opt/isaacsim`, `/opt/isaaclab` and their
`current` links stay root's, so only root switches versions. Images are made for other people: a bake keeps
root-owned trees, and `image-generalize` refuses trees that someone else owns.

**One PAI job at a time.** A lease in `/var/lib/pai-desktop/lease.json` covers all the steps of one command. One more
job may wait up to 30 minutes, and a third exits 73 at once, so SSM Agent keeps workers free for EDH. Heavy work runs
with low CPU and IO weight.

**Proxies.** Proxies that EDH sets in `/etc/environment` are parsed, never sourced, and passed on.

## What the documents never do

- **No GPU driver and no kernel change.** EDH installs the NVIDIA GRID driver, and the documents check it (branch 580
  or newer). They stop when the next boot would start a kernel without EDH's driver module. They refuse any apt
  change to EDH's kernel, driver, display or boot packages.
- **Nothing in home folders or `/apps`.** Tools that run as the owner get `HOME` under
  `/var/cache/pai/<owner>/.pai-ctx`. Nobody joins a privileged group such as `docker`. User namespaces, AppArmor and
  sudoers stay as they are.
- **No listener.** The verify step compares the listeners outside loopback with those from before the run.
- **No reboot**, the image documents included.
- **No secrets.** The documents take, store and print none. The short-lived ECR token of `addon-isaaclab-image` goes
  from the AWS CLI to Podman's standard input and an owner-only file, which is then removed.
- **Root runs no downloaded code.** Downloads and builds run as the account `pai-installer`, without a login shell or
  sudo. Root only installs packages and switches finished trees into place.
- **Only pinned artifacts.** Archives and uv are pinned by SHA-256, git sources by commit, and Python packages by
  hashed or frozen locks. Apt repositories need pinned key fingerprints. Every download uses HTTPS with TLS 1.2 or
  later.
- **Parameters only as environment variables.** Each parameter arrives as an `SSM_<Name>` variable with an anchored
  pattern or a list of allowed values, never by `{{ }}` substitution. The owner, the cluster and the node type come
  from EDH's instance tags.

## Rendering

The renderer needs only the Python standard library:

```bash
python3 -I edh-on-aws/desktop/render.py --site <site file>    # tested live
python3 -I edh-on-aws/desktop/render.py --example --check     # offline (CI)
```

The first command renders the documents for one EDH cluster into `edh-on-aws/desktop/build/`, which Git ignores. The
second uses neutral placeholders, writes nothing and ends with this line:

```text
release 1: all 10 documents pass (nothing written)
```

Run `render.py --example` without `--check` before `terraform -chdir=edh-on-aws/infra test`, which reads its output.

| File | Content |
|---|---|
| `documents/<key>.json` | The exact content of each SSM `Command` document |
| `manifest.json` | Names, kinds, revisions, SHA-256, sizes, parameters and steps of the documents, and the release |
| `review/<key>/<step>.sh`, `review/runtime.sh` | Every rendered script, for reading and for tests |

With `--out <folder>`, set `desktop_documents_dir` in `edh-on-aws/infra` to that folder. When `edh-on-aws/infra`
deploys the output, it:

- refuses output rendered for another cluster, settings parameter or document prefix;
- sends each document unchanged. The renderer has checked its size (at most 61,440 bytes, or 65,536 escaped) and
  that it has no `{{`, `@@` or xtrace;
- deploys the runtime library first, because a document refuses a library with another SHA-256 (exit 69);
- writes the settings parameter last. It holds the release floor `min_release`: documents refuse a lower release
  (exit 65).

The desktop role, the desktop's shared machine role, reads the library and the settings parameter.
`AmazonSSMManagedInstanceCore` allows both; a custom desktop role must grant `ssm:GetDocument` and
`ssm:GetParameter` on them. Every value that is specific to your cluster, such as its id or Region, comes from the
site file.

### The site file

Copy [`site.example.json`](site.example.json) to a file outside the repository, for example `~/pai-site.json`. Every
value is non-secret, and the renderer checks each one.

| Key | What to set | Changes a revision? |
|---|---|---|
| `cluster_id` | Your EDH cluster id; the documents accept only its desktops | no |
| `document_prefix` | `<project_name>-<environment>-edh-<cluster_id>-desktop-` | no |
| `settings_parameter` | `/<project_name>/edh/desktop-software` | no |
| `pai_cli.repository`, `pai_cli.commit` | Where the `pai` stage gets the CLI: an https URL without credentials, and a full commit SHA | yes (`pai`) |
| `pai_cli.artifact_s3_uri`, `.artifact_sha256` | Optional, for a private fork: a `git archive` of that commit in your S3 bucket, and its SHA-256 | yes (`pai`) |
| `isaac_lab_image.repository`, `.tag` | Optional: your team's Isaac Lab image in this account's ECR, for `addon-isaaclab-image` | yes (that add-on) |
| `isaacsim_archive_mirror_s3_uri` | Optional: a staged copy of the Isaac Sim archive; the pinned SHA-256 still applies | no |
| `edh.endpoint`, `edh.tls_pin_sha256` or `edh.ca_bundle_b64`, `edh.region` | Your portal, its certificate pin or CA bundle (base64 of a PEM file), and the Region | no; written every run |
| `subordinate_ids.base`, `.uid_offset`, `.directory_max_id` | The ID ranges for rootless containers: 65,536 IDs per user | no |
| `image_bake_project` | The EDH desktop project for image bakes (default `pai-image-bake`) | no |

- Set each optional pair together, or leave both of its values empty.
- The `edh` values become `/etc/pai/config.json`, so `pai edh login` on the desktop needs no flags.
- Every desktop user's UID must lie between `uid_offset` and `directory_max_id` (defaults 5001 and 65533).
- An archive or a mirror also needs the same URI in `edh-on-aws/infra`: `pai_cli_artifact_s3_uri` or
  `isaacsim_archive_mirror_s3_uri`. Encrypt it with SSE-S3 or the AWS managed key, because the desktop read policy
  never grants `kms:Decrypt`.
- `isaac_lab_image` needs `enable_desktop_containers = true` in `edh-on-aws/infra`.

## Pins, revisions and releases

`versions.env` holds every version, digest and source. The renderer checks each value against its key's suffix, for
example 64 hex digits for `_SHA256`.

A step's revision hashes four parts: the core prelude and helper (`prelude-core.sh`, `lib/core.py`), the step's
pins, the site values that change what it installs, and its body without comments. So a change re-runs only the
stages that use it:

| Change | What runs again on the next install |
|---|---|
| The Isaac Sim version or archive digest | `isaacsim`, then `isaaclab` |
| The Isaac Lab tag, commit or extras | `isaaclab` |
| The uv version | `base` and `isaaclab` |
| The NVIDIA Container Toolkit version or key | `containers` |
| `pai_cli.commit`, or the private-fork archive, in the site file | `pai` |
| `prelude-core.sh` or `lib/core.py` | every stage |
| `prelude-log.sh`, comments, location-only site values | no stage |

**Releases.** Bump `PAI_DESKTOP_RELEASE` with every change of what the documents do. Desktops refuse a document below
the release floor, and below the highest release they have run. The floor is `desktop_software_min_release` in
`edh-on-aws/infra`, by default the current release. To roll back, publish the old content under a new, higher
release.

Old document versions stay callable by number. After a release that fixes a document, delete its retired versions.

> **Warning:** Always pass `--document-version`. Without it, `aws ssm delete-document` deletes every version of the
> document, including the one that installs use.

```bash
aws ssm list-document-versions --name <document>                    # not tested live
aws ssm delete-document --name <document> --document-version <n>    # not tested live
```

The whole update routine is in [A new PAI release](../docs/reference/operations.md#a-new-pai-release).

**The pai CLI lock.** `pai-cli.requirements.txt` is the CLI's hashed dependency lock, and its header holds the
command that generates it. Regenerate it when the dependencies in `pyproject.toml` change.

### Update the pai CLI on desktops

Set `pai_cli.commit` in your site file to the new commit, its full 40-character id. Push that commit first, because
the `pai` stage fetches it from `pai_cli.repository`. A private fork uses an archive of that commit instead: replace
`pai_cli.artifact_s3_uri` and `.artifact_sha256`, and set the same URI in `pai_cli_artifact_s3_uri` of
`edh-on-aws/infra`. Then:

```bash
python3 -I edh-on-aws/desktop/render.py --site <site file>   # tested live
terraform -chdir=edh-on-aws/infra apply                     # tested live
pai edh desktop install <desktop>                           # tested live
```

Only the `pai` stage runs again, which the offline tests check. Each command ran live, but an update that changes
only this pin has no live run. Run the install with your install identity, not with the identity that applies
`edh-on-aws/infra`. The step-by-step version for desktop users is in
[Update the pai CLI on your desktop](../docs/gpu-desktop.md#update-the-pai-cli-on-your-desktop).

## The documents

[`catalog.json`](catalog.json) lists them, and the renderer adds the `runtime` library. A deployed document is named
`<document_prefix><key>`. In Run Command, hyphens in step names become underscores: `s20-base` is `s20_base`.

| Key | Kind | Steps | Sent by | What it changes |
|---|---|---|---|---|
| `setup` | setup | `s00-prepare`, `s10-preflight`, `s20-base`, `s25-owner`, `s30-isaacsim`, `s40-isaaclab`, `s50-containers`, `s60-pai`, `s70-owner-trees`, `s90-verify`, `s99-finish` | `pai edh desktop install <desktop>`; also `pai edh image bake` | `/opt`, apt packages, `/etc/pai`, `/etc/profile.d`, the owner's cache |
| `addon-ros2` | add-on | prepare, check, `s20-ros2`, finish | `--addons ros2` | ROS 2 Jazzy apt packages and `pai-ros2-shell` |
| `addon-docker` | add-on | prepare, check, `s20-docker`, finish | `--addons docker` | Docker Engine, rootless for the owner only |
| `addon-isaaclab-image` | add-on | prepare, check, `s20-isaaclab-image`, finish | `--addons isaaclab-image` | One image in the owner's rootless Podman storage |
| `status` | op | one | `--status`; the install and `--dry-run` read it too | Nothing: prints one JSON line |
| `cancel` | op | one | `--cancel` | Stops one PAI job |
| `logs` | op | one | `--logs`, when the PAI log group is not readable | Nothing: prints the tail of a step log |
| `image-prepare` | image | prepare, `s10-kernel`, finish | `pai edh image bake` | Checks EDH's driver and kernel, installs the X boot unit `pai-xconfig-busid` |
| `image-generalize` | image | one | `pai edh image bake` | Removes per-instance and per-owner state before an image capture |
| `runtime` | library | `exit 0` | nobody | Nothing: it holds the shared code |

`--remove-addon ros2` sends an add-on's document with `Mode=remove`. The image documents exist only with
`enable_desktop_image_documents = true`. `image-prepare` runs only on a desktop of the image-bake project and changes
neither the kernel nor the driver. On such a desktop, `image-generalize` runs only after `image-prepare`. There it
also removes the builder's identity: DCV's key pair, the directory join, EDH's bootstrap marker, the SSH host keys,
the random seed and the cloud-init state. Its last line is `PAI-IMAGE-MANIFEST <json>`.

## Exit codes of the documents

These are the codes of the documents' steps on the desktop. `pai edh desktop install` reports its own codes: see
[Scripts, agents and exit codes](../docs/commands.md#scripts-agents-and-exit-codes).

| Code | Meaning |
|---|---|
| 0 | Done, skipped or not run |
| 1 | Failed, with the reason in the `FATAL:` line and the summary |
| 64 | A parameter or site value is invalid, or SSM Agent is older than 3.3.2746.0 |
| 65 | Wrong target (not a desktop of this cluster, an unclaimed pool member, not Ubuntu 24.04 x86_64), or a retired release |
| 69 | A prerequisite is missing or failed: the runtime library, a stage, or the owner's session |
| 73 | Gave up waiting in the PAI queue, or the desktop is busy |
| 75 | Try again later: EDH's bootstrap did not finish in time, or the settings parameter could not be read |
| 143 | Canceled |

## The runtime library and the documents' layout

<details>
<summary>How the documents share their code, and what a rendered step contains</summary>

The shared code is the prelude (`prelude-core.sh`, `prelude-log.sh`) and the Python helper (`lib/*.py`). SSM's 64 KB
limit leaves no room to repeat it in every document, so it is a document of its own, `runtime`. Its only step is
`exit 0`, and the code is the second string of that step's `runCommand`.

The first step of `setup`, the add-ons and `image-prepare` reads it with the desktop role (`aws ssm get-document`). It
uses the code only when its SHA-256 equals the value rendered into that step. It then installs the code under
`/var/lib/pai-desktop/lib/`, named by its content hash, for the later steps. The one-step documents (`status`,
`cancel`, `logs`, `image-generalize`) carry what they need inline.

A rendered step holds, in this order:

1. `#!/bin/bash`;
2. read-only identity lines: step, kind, stage and revision;
3. `readonly PIN_<KEY>='<value>'` for the `versions.env` keys it uses;
4. `SITE_<KEY>` lines for its site values;
5. the runtime loader;
6. the body.

Full-line comments are stripped, and every rendered script is plain text.

</details>

## Tests

`tests/edh/test_desktop_documents.py` covers rendering, revisions, content rules, shell syntax (`bash -n`, and
`shellcheck` where installed) and the helper's behavior in a scratch folder.

## Next

- [Get a GPU desktop with Isaac Sim and Isaac Lab](../docs/gpu-desktop.md)
- [Desktop software: what the setup creates](../docs/reference/setup-steps.md#desktop-software-what-the-setup-creates)
- [Security and identities (reference)](../docs/reference/security.md)
