# Desktop software for EDH GPU desktops

This folder is the source of the install scripts that put Isaac Sim 6.2.0.0, Isaac Lab v3.0.0, rootless containers
and the `pai` CLI on an EDH GPU desktop. It is written for the people who maintain those scripts. Engineers who only
want the software on their desktop follow [GPU desktops](../docs/gpu-desktop.md).

The scripts are SSM Command documents, which AWS Systems Manager runs on the desktop. You generate them from a site
file, which holds your cluster's desktop-software settings and stays outside the repository. `edh-on-aws/infra`
deploys them when `enable_desktop_software = true`.

`pai edh desktop install <desktop>` then sends them from your computer with your install identity, the AWS identity
that holds the PAI Toolchain's install permission. It refuses the credentials of an EC2 instance role, because every
desktop of the cluster shares that role. Refusing an install on another user's desktop is not tested live.

No EDH administrator is needed after the one-time setup, and EDH's user data and bootstrap hooks are never used. SSM
Agent runs every step as root, while EDH users have no sudo. The documents therefore follow the strict rules in
[What the documents never do](#what-the-documents-never-do). The AWS side is described in
[what the setup creates](../docs/reference/setup-steps.md#desktop-software-what-the-setup-creates) and in
[security and identities](../docs/reference/security.md).

The `pai` stage also puts a second copy of the `pai` CLI on the desktop. Your own computer stays the main place to
run `pai`, and [Update the pai CLI on desktops](#update-the-pai-cli-on-desktops) keeps the desktop copy current.

## Setup stages

An install runs these stages in order, with the versions from [`versions.env`](versions.env):

- `base`: base packages, uv, the accounts `pai-installer` and `pai-smoke`, and an upgrade deny list for the kernel
  and the driver.
- `owner`: the owner's cache folder, subordinate IDs for rootless containers, `/etc/pai/config.json`, and the
  owner's GNOME settings (no screen lock, no idle blanking, no not-responding dialog).
- `isaacsim`: Isaac Sim 6.2.0.0 in `/opt/isaacsim/<version>`, with the launcher `isaacsim`.
- `isaaclab`: Isaac Lab v3.0.0 at its pinned commit, a venv on Kit's Python, and the launchers `isaaclab`,
  `isaaclab-python` and `pai-isaaclab-workspace`.
- `containers`: rootless Podman and the NVIDIA Container Toolkit with CDI, so that containers see the GPU.
- `pai`: the `pai` CLI at the site file's commit, the shim `/usr/local/bin/pai` and an environment module.
- `owner-trees`: hands the current Isaac Sim and Isaac Lab trees to the desktop owner.

`owner` and `owner-trees` run on every install. The other stages run only when they changed: a stage is skipped
while its revision, a hash of what it installs, is unchanged and a quick check passes. A stage that runs repairs only
what is missing.

Two options change this. `--stages` chooses among `base`, `isaacsim`, `isaaclab`, `containers` and `pai`, and
`--repair` runs the selected stages in full.

To add a short self-test to the verify step, install with:

```bash
pai edh desktop install <desktop> --smoke --accept-eula
```

Isaac Sim then starts headless, and Isaac Lab trains `Isaac-Cartpole-Direct` for two iterations, as the account
`pai-smoke`. The license is accepted for those processes only, and the test needs an idle GPU.

## On the desktop

The install writes these paths:

- The current `/opt/isaacsim/<version>` and `/opt/isaaclab/<version>-<rev>` trees. The stages write them, then
  `s70-owner-trees` gives them to the desktop owner, not writable by others. On an image builder or a bake desktop
  they stay root's.
- `/opt/isaacsim`, `/opt/isaaclab`, `/opt/pai/cli/<commit>-<rev>` and their `current` links: root's and read-only
  for users, written by the stages.
- `/usr/local/bin/{isaacsim,isaaclab,isaaclab-python,pai-isaaclab-workspace,pai,uv,uvx,pai-ros2-shell}`: root 0755,
  written by the stages and add-ons.
- `/etc/profile.d/z50-pai-desktop.sh`, `z90-pai-modules.sh`, `/etc/pai/config.json` and
  `/etc/pai/containers/storage.conf`: root 0644, written by `base`, `pai`, `owner` and `containers`.
- `/var/lib/pai-desktop/`, with markers, the lease, runs and the runtime library: root 0700, written by every step.
- `/var/lib/pai-desktop-public/status.json`: root 0644, written by every finish step for users without AWS
  credentials.
- `/var/log/pai-desktop/runs/<run>/<step>.log` and `/var/log/pai-desktop/events.jsonl`: root 0600, written by every
  step.
- `/var/cache/pai/<owner>/`: the owner's, 0700, for the owner's tools such as caches and container storage.

The desktop owner has full control of their desktop, by design. The current Isaac Sim and Isaac Lab trees are the
owner's, because Kit and Isaac Lab keep data and settings in them. Later installs run code from those trees and
change files in them as root, so the owner can influence root on that desktop. Treat each desktop owner as the
administrator of that desktop.

`/opt/isaacsim`, `/opt/isaaclab` and their `current` links stay root's, so only root switches versions. Images are
made for other people, so a bake keeps root-owned trees, and `image-generalize` refuses trees that someone else owns.

One PAI Toolchain job runs on a desktop at a time. A lease in `/var/lib/pai-desktop/lease.json` covers all the steps
of one command. One more job may wait up to 30 minutes, and a third exits 73 at once, so that SSM Agent keeps workers
free for EDH. Heavy work runs with low CPU and IO weight.

Proxies that EDH sets in `/etc/environment` are parsed, never sourced, and passed on.

## What the documents never do

- They change no GPU driver and no kernel. EDH installs the NVIDIA GRID driver, and the documents check it (branch
  580 or newer). They stop when the next boot would start a kernel without EDH's driver module, and they refuse any
  apt change to EDH's kernel, driver, display or boot packages.
- They write nothing in home folders or `/apps`, except the owner step's GNOME settings, which it writes as the
  owner into the owner's dconf database (`~/.config/dconf/user`). Tools that run as the owner get `HOME` under
  `/var/cache/pai/<owner>/.pai-ctx`. Nobody joins a privileged group such as `docker`, and user namespaces, AppArmor
  and sudoers stay as they are.
- They open no listener. The verify step compares the listeners outside loopback with those from before the run.
- They never reboot, the image documents included.
- They take, store and print no secrets. The short-lived ECR token of `addon-isaaclab-image` goes from the AWS CLI to
  Podman's standard input and an owner-only file, which is then removed.
- Root runs no downloaded code. Downloads and builds run as the account `pai-installer`, without a login shell or
  sudo. Root only installs packages and switches finished trees into place.
- They use only pinned artifacts. Archives and uv are pinned by SHA-256, git sources by commit, and Python packages by
  hashed or frozen locks. Apt repositories need pinned key fingerprints, and every download uses HTTPS with TLS 1.2
  or later.
- They take parameters only as environment variables. Each parameter arrives as an `SSM_<Name>` variable with an
  anchored pattern or a list of allowed values, never by `{{ }}` substitution. The owner, the cluster and the node
  type come from EDH's instance tags.

## Generate and deploy the documents

The renderer needs only the Python standard library. `<site file>` stands for your copy of the site file, for example
`~/pai-site.json`.

1. Generate the documents for your cluster. They go to `edh-on-aws/desktop/build/`, which Git ignores:

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site <site file>
   ```

   With `--out <folder>` they go to that folder instead. Then set `desktop_documents_dir` in `edh-on-aws/infra` to
   that folder.

2. Deploy them, with `enable_desktop_software = true` in `edh-on-aws/infra`:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

The output folder holds `documents/<key>.json`, the exact content of each SSM `Command` document, and
`manifest.json`, with the names, kinds, revisions, SHA-256, sizes, parameters and steps of the documents, and the
release. `review/<key>/<step>.sh` and `review/runtime.sh` hold every rendered script, for reading and for tests.

The apply refuses output rendered for another cluster, settings parameter or document prefix. It sends each document
unchanged: the renderer has already checked that it is at most 61,440 bytes, or 65,536 escaped, and holds no `{{`,
`@@` or xtrace. The apply deploys the runtime library first, because a document refuses a library with another
SHA-256 (exit 69). It writes the settings parameter last. That parameter holds the release floor `min_release`, and
documents refuse a lower release (exit 65).

The desktop role, the desktop's shared machine role, reads the library and the settings parameter.
`AmazonSSMManagedInstanceCore` allows both. A custom desktop role must grant `ssm:GetDocument` and `ssm:GetParameter`
on them.

To check the renderer without a site file, for example in CI, render the example. It uses neutral placeholders and
writes nothing:

```bash
python3 -I edh-on-aws/desktop/render.py --example --check
```

It ends with:

```text
release 1: all 10 documents pass (nothing written)
```

`terraform -chdir=edh-on-aws/infra test` reads the rendered example, so run `render.py --example` without `--check`
before it.

### The site file

Copy [`site.example.json`](site.example.json) to a file outside the repository, for example `~/pai-site.json`. Every
value is non-secret, and the renderer checks each one. Every value that is specific to your cluster, such as its id or
Region, comes from this file.

- `cluster_id`: your EDH cluster id. The documents accept only its desktops.
- `document_prefix`: `<project_name>-<environment>-edh-<cluster_id>-desktop-`.
- `settings_parameter`: `/<project_name>/edh/desktop-software`.
- `pai_cli.repository` and `pai_cli.commit`: where the `pai` stage gets the CLI, as an https URL without credentials
  and a full commit SHA.
- `pai_cli.artifact_s3_uri` and `pai_cli.artifact_sha256`: optional, for a private fork. A `git archive` of that
  commit in your S3 bucket, and its SHA-256. The private-fork archive is not tested live.
- `isaac_lab_image.repository` and `isaac_lab_image.tag`: optional, your team's Isaac Lab image in this account's
  ECR, for `addon-isaaclab-image`.
- `isaacsim_archive_mirror_s3_uri`: optional, a staged copy of the Isaac Sim archive. The pinned SHA-256 still
  applies. The mirror is not tested live.
- `edh.endpoint`, `edh.tls_pin_sha256` or `edh.ca_bundle_b64`, and `edh.region`: your portal, its certificate pin or
  CA bundle (base64 of a PEM file), and the Region.
- `subordinate_ids.base`, `subordinate_ids.uid_offset` and `subordinate_ids.directory_max_id`: the ID ranges for
  rootless containers, 65,536 IDs per user.
- `image_bake_project`: the EDH desktop project for image bakes, by default `pai-image-bake`.

Changing a `pai_cli` value re-runs the `pai` stage, and changing `isaac_lab_image` re-runs its add-on. The other keys
change no revision. The `edh` values are written on every run and become `/etc/pai/config.json`, so `pai edh login`
on the desktop needs no flags.

A few rules apply to the values:

- Set each optional pair together, or leave both of its values empty.
- Every desktop user's UID must lie between `uid_offset` and `directory_max_id` (defaults 5001 and 65533).
- An archive or a mirror also needs the same URI in `edh-on-aws/infra`, as `pai_cli_artifact_s3_uri` or
  `isaacsim_archive_mirror_s3_uri`. Encrypt it with SSE-S3 or the AWS managed key, because the desktop read policy
  never grants `kms:Decrypt`.
- `isaac_lab_image` needs `enable_desktop_containers = true` in `edh-on-aws/infra`.

## Pins, revisions and releases

`versions.env` holds every version, digest and source. The renderer checks each value against its key's suffix, for
example 64 hex digits for `_SHA256`.

A step's revision hashes four parts: the core prelude and helper (`prelude-core.sh` and `lib/core.py`), the step's
pins, the site values that change what it installs, and its body without comments. A change therefore re-runs only
the stages that use it:

- the Isaac Sim version or archive digest: `isaacsim`, then `isaaclab`;
- the Isaac Lab tag, commit or extras: `isaaclab`;
- the uv version: `base` and `isaaclab`;
- the NVIDIA Container Toolkit version or key: `containers`;
- `pai_cli.commit`, or the private-fork archive, in the site file: `pai`;
- `prelude-core.sh` or `lib/core.py`: every stage;
- `prelude-log.sh`, comments and location-only site values: no stage.

Every change of what the documents do needs a new release, so bump `PAI_DESKTOP_RELEASE` with it. Desktops refuse a
document below the release floor, and below the highest release they have run. The floor is
`desktop_software_min_release` in `edh-on-aws/infra`, by default the current release. To roll back, publish the old
content under a new, higher release.

The full routine for a new release is in [operations](../docs/reference/operations.md#update-to-a-new-release-of-the-pai-toolchain).

### Delete retired document versions

Old document versions stay callable by number, so after a release that fixes a document, delete its retired
versions. Always pass `--document-version`: without it, `aws ssm delete-document` deletes every version of the
document, including the one that installs use. Neither command below is tested live.

1. List the versions of the document:

   ```bash
   aws ssm list-document-versions --name <document>
   ```

2. Delete each retired version by its number:

   ```bash
   aws ssm delete-document --name <document> --document-version <n>
   ```

### Regenerate the pai CLI lock

`pai-cli.requirements.txt` is the CLI's hashed dependency lock, and its header holds the command that generates it.
Regenerate it when the dependencies in `pyproject.toml` change.

### Update the pai CLI on desktops

The `pai` stage installs the CLI at the commit that the site file names. To move desktops to a new commit, you change
the site file, deploy the new documents and install again. Only the `pai` stage runs again, which the offline tests
check. An update that changes only this pin is not tested live.

1. Push the new commit, because the `pai` stage fetches it from `pai_cli.repository`.

2. Edit your site file and set `pai_cli.commit` to the full 40-character id of that commit. Leave
   `pai_cli.repository` as it is:

   ```json
   "pai_cli": { "repository": "<repository URL>", "commit": "<git rev-parse HEAD>" }
   ```

   A private fork uses an archive of that commit instead. Replace `pai_cli.artifact_s3_uri` and
   `pai_cli.artifact_sha256`, and set the same URI in `pai_cli_artifact_s3_uri` of `edh-on-aws/infra`.

3. Generate the documents again:

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site <site file>
   ```

4. Deploy them:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

5. Install on each desktop. Use your install identity, not the identity that applies `edh-on-aws/infra`:

   ```bash
   pai edh desktop install <desktop>
   ```

Desktop users follow [Update the pai CLI on your desktop](../docs/gpu-desktop.md#update-the-pai-cli-on-your-desktop).

## The documents

[`catalog.json`](catalog.json) lists the documents, and the renderer adds the `runtime` library. A deployed document
is named `<document_prefix><key>`. In Run Command, hyphens in step names become underscores: `s20-base` is
`s20_base`.

`setup` is the install itself. Its steps are `s00-prepare`, `s10-preflight`, `s20-base`, `s25-owner`,
`s30-isaacsim`, `s40-isaaclab`, `s50-containers`, `s60-pai`, `s70-owner-trees`, `s90-verify` and `s99-finish`.
`pai edh desktop install <desktop>` sends it, and so does `pai edh image bake`. It changes `/opt`, apt packages,
`/etc/pai`, `/etc/profile.d` and the owner's cache.

The three add-ons each run a prepare step, a check step, their own install step and a finish step. They are not
tested live.

- `addon-ros2`, sent by `--addons ros2`, installs the ROS 2 Jazzy apt packages and `pai-ros2-shell` in its step
  `s20-ros2`.
- `addon-docker`, sent by `--addons docker`, installs Docker Engine, rootless for the owner only, in `s20-docker`.
- `addon-isaaclab-image`, sent by `--addons isaaclab-image`, puts one image into the owner's rootless Podman storage
  in `s20-isaaclab-image`.

`--remove-addon ros2` sends an add-on's document with `Mode=remove`.

Three one-step documents serve the install command:

- `status`, sent by `--status`, prints one JSON line and changes nothing. The install and `--dry-run` read it too.
- `cancel`, sent by `--cancel`, stops one PAI Toolchain job. It is not tested live.
- `logs`, sent by `--logs` when the PAI Toolchain's log group is not readable, prints the tail of a step log and
  changes nothing. It is not tested live.

`pai edh image bake` also sends two image documents. They exist only with `enable_desktop_image_documents = true`,
and they are not tested live.

- `image-prepare`, with the steps prepare, `s10-kernel` and finish, checks EDH's driver and kernel and installs the
  X boot unit `pai-xconfig-busid`. It runs only on a desktop of the image-bake project and changes neither the kernel
  nor the driver.
- `image-generalize`, with one step, removes per-instance and per-owner state before an image capture. On a desktop
  of the image-bake project it runs only after `image-prepare`. There it also removes the builder's identity: DCV's
  key pair, the directory join, EDH's bootstrap marker, the SSH host keys, the random seed and the cloud-init state.
  Its last line is `PAI-IMAGE-MANIFEST <json>`.

`runtime` is the library. Nobody sends it: its only step is `exit 0`, and it holds the shared code.

## Exit codes of the documents

These are the codes of the documents' steps on the desktop. `pai edh desktop install` reports its own codes, listed
in [Scripts, agents and exit codes](../docs/commands.md#scripts-agents-and-exit-codes).

| Code | Meaning |
|---|---|
| 0 | Done, skipped or not run |
| 1 | Failed, with the reason in the `FATAL:` line and the summary |
| 64 | A parameter or site value is invalid, or SSM Agent is older than 3.3.2746.0 |
| 65 | Wrong target (not a desktop of this cluster, an unclaimed pool member, not Ubuntu 24.04 x86_64), or a retired release |
| 69 | A prerequisite is missing or failed: the runtime library, a stage, or the owner's session |
| 73 | Gave up waiting in the PAI Toolchain's queue, or the desktop is busy |
| 75 | Try again later: EDH's bootstrap did not finish in time, or the settings parameter could not be read |
| 143 | Canceled |

## The runtime library and the documents' layout

The shared code is the prelude (`prelude-core.sh`, `prelude-log.sh`) and the Python helper (`lib/*.py`). SSM's 64 KB
limit leaves no room to repeat it in every document, so it is a document of its own, `runtime`. Its only step is
`exit 0`, and the code is the second string of that step's `runCommand`.

The first step of `setup`, of the add-ons and of `image-prepare` reads it with the desktop role
(`aws ssm get-document`). It uses the code only when its SHA-256 equals the value rendered into that step. It then
installs the code under `/var/lib/pai-desktop/lib/`, named by its content hash, for the later steps. The one-step
documents (`status`, `cancel`, `logs`, `image-generalize`) carry what they need inline.

A rendered step holds, in this order:

1. `#!/bin/bash`;
2. read-only identity lines: step, kind, stage and revision;
3. `readonly PIN_<KEY>='<value>'` for the `versions.env` keys it uses;
4. `SITE_<KEY>` lines for its site values;
5. the runtime loader;
6. the body.

Full-line comments are stripped, and every rendered script is plain text.

## Tests

`tests/edh/test_desktop_documents.py` covers rendering, revisions, content rules, shell syntax (`bash -n`, and
`shellcheck` where installed) and the helper's behavior in a scratch folder.
