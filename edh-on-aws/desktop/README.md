# PAI desktop software: SSM Command documents for EDH GPU desktops

> **Preview, work in progress.** This folder is the source of the SSM documents. `edh-on-aws/infra` deploys
> them, and `pai edh desktop install` sends them. Neither side is final yet.

Users install the PAI software on their own EDH GPU desktops with SSM Run Command:
- one **setup** document with ordered, idempotent stages;
- optional **add-ons**;
- small **op** documents for status, cancel and logs.

They send them with their own AWS identity, from their laptop or from the desktop. No EDH operator is needed after
the one-time setup, and EDH user data, bootstrap hooks and EDH's own run-command features are never used.

SSM Agent runs every step as root. Ordinary EDH users have no sudo, so these documents are a privilege boundary.
That is why they follow the rules below and why everything here is fixed content rendered from this folder.

## What the documents never do

- **GPU driver and kernel.** They never install, upgrade or replace a GPU driver: no `ubuntu-drivers`, no
  `nvidia-driver-*` packages, no runfiles. EDH installs the NVIDIA GRID driver. The documents wait for EDH's
  bootstrap and check the driver's minimum branch. On EDH desktops they never change the kernel: they verify EDH's
  holds and stop when the next boot would start a kernel without EDH's driver module. Only `image-prepare` sets up a
  kernel line, and only on a driver-free PAI image builder.
- **Users' files.** They never write into a home folder or into `/apps`. Anything that runs as the desktop owner
  gets `HOME` and the XDG folders under `/var/cache/pai/<owner>/.pai-ctx`. They never add anyone to a privileged
  group, such as `docker`, and never relax a security setting such as user namespaces, AppArmor or sudoers.
- **Network.** They never open a listener or publish a port. The verify step compares the listeners with those
  before the run.
- **Reboots.** They never reboot, except `image-prepare` on a PAI image builder (exit code 194, guarded: at most
  three reboots per run).
- **Secrets.** They never take a secret as a parameter, store one or print one. The one short-lived value they
  handle is the ECR registry token of the `addon-isaaclab-image` document. It goes from the AWS CLI straight to
  Podman's standard input and into an owner-only file that is removed again.
- **Root runs no downloaded code.** Downloads, extraction and builds run as the system account `pai-installer` (no
  login shell, no sudo). Root installs packages, takes ownership of finished trees and switches them into place.
- **Only pinned artifacts.** SHA-256 for archives and the uv release, exact commits for git sources, uv's lock
  with `--frozen` and a `--require-hashes` lock for the `pai` CLI, and signed apt repositories with pinned key
  fingerprints. Every curl call uses `--proto '=https'` and TLS 1.2 or later. Certificate verification is never
  switched off.
- **Parameters.** No `{{ }}` substitution anywhere. Parameters arrive only as `SSM_<Name>` environment variables
  (`interpolationType: ENV_VAR`). Each has an anchored pattern or a list of allowed values, and the scripts check
  them again. The desktop owner, the cluster and the node type come from EDH's instance tags in instance metadata,
  never from a parameter.

## The documents

`catalog.json` lists them. The deployed name is `<document_prefix><key>`, where the site file gives the prefix.

| Key | Kind | Steps | Who sends it | What it changes |
|---|---|---|---|---|
| `setup` | setup | `s00-prepare`, `s10-preflight`, `s20-base`, `s25-owner`, `s30-isaacsim`, `s40-isaaclab`, `s50-containers`, `s60-pai`, `s70-owner-trees`, `s90-verify`, `s99-finish` | users | `/opt`, apt packages, `/etc/pai`, `/etc/profile.d`, the owner's cache folder |
| `addon-ros2` | add-on | prepare, check, `s20-ros2`, finish | users | ROS 2 Jazzy apt packages, `pai-ros2-shell` |
| `addon-docker` | add-on | prepare, check, `s20-docker`, finish | users | Docker Engine, rootless for the owner only |
| `addon-isaaclab-image` | add-on | prepare, check, `s20-isaaclab-image`, finish | users | one image in the owner's rootless Podman storage |
| `status` | op | one | users | nothing (one JSON line) |
| `cancel` | op | one | users | stops one PAI job |
| `logs` | op | one | users | nothing (the tail of a local step log) |
| `image-prepare` | image | prepare, `s10-kernel`, finish | PAI maintainers | on a desktop of the image-bake project (`pai edh image bake`): checks EDH's driver and kernel, installs the X boot unit `pai-xconfig-busid` (embedded from `image/`) and records the preparation, never a kernel or driver change and never a reboot; on a driver-free PAI image builder: the kernel line (reboots once) |
| `image-generalize` | image | one | PAI maintainers | removes per-instance and per-owner state before an image capture; on a bake desktop only after `image-prepare`, and also the builder's identity (DCV key pair, directory join, EDH's bootstrap marker, SSH host keys, random seed, cloud-init state); its last line is `PAI-IMAGE-MANIFEST <json>` |
| `runtime` | library | `exit 0` | nobody | nothing: it holds the shared code (see below) |

### Setup stages

| Stage | Kind | Installs |
|---|---|---|
| `base` | revision | apt hygiene; base packages through the apt guard; uv; PAI's unattended-upgrades deny list for kernel and driver packages (EDH's periodic settings stay); the `pai-installer` and `pai-smoke` accounts; the cache snippet |
| `owner` | always | the owner's `/var/cache/pai/<owner>` (0700); subordinate IDs per UID; `/etc/pai/config.json` and the CA file from the site file |
| `isaacsim` | revision | Isaac Sim standalone in `/opt/isaacsim/<version>`, the launcher `isaacsim` |
| `isaaclab` | revision | Isaac Lab in `/opt/isaaclab/<version>-<revision>`: a checkout at the pinned commit; a venv on Kit's Python made with `uv sync --frozen --inexact`; the launchers `isaaclab`, `isaaclab-python` and `pai-isaaclab-workspace` |
| `containers` | revision | rootless Podman and the NVIDIA Container Toolkit with CDI (`nvidia-cdi-refresh`), storage under `/var/cache/pai/<user>/containers` |
| `pai` | revision | the `pai` CLI in `/opt/pai/cli/<commit>-<revision>`, the shim `/usr/local/bin/pai`, an environment module |

Steps without a revision (prepare, preflight, owner, owner-trees, verify, finish) run on every call. A revision stage is
**skipped** when its done marker holds the current revision and a quick live check passes. With `Mode=repair` the
selected stages run in full. Stages converge: a stage that runs repairs only what is missing.

## The runtime library and the documents' layout

The shared code is the prelude (`prelude-core.sh`, `prelude-log.sh`) and the Python helper (`lib/*.py`). It is too
large to repeat in every document within SSM's 64 KB limit, so it is a document of its own, `runtime`:
- It is a Command document whose only step is `exit 0`. The code is the second string of that step's
  `runCommand`.
- The first step of `setup`, the add-ons and `image-prepare` reads it with the desktop's instance role
  (`aws ssm get-document`). It uses the code only when its SHA-256 equals the value rendered into that step.
- It installs the code under `/var/lib/pai-desktop/lib/`, named by the hash of its full content, for the later
  steps.

The one-step documents (`status`, `cancel`, `logs`, `image-generalize`) carry the parts they need inline.

A rendered step consists of:
1. `#!/bin/bash`;
2. read-only identity lines (step, kind, stage, revision);
3. `readonly PIN_<KEY>='<value>'` for the `versions.env` keys the step uses;
4. `SITE_<KEY>` lines for the site values it uses;
5. the runtime loader;
6. the body.

Full-line comments are stripped. All rendered scripts are plain text.

## Rendering

The renderer uses the standard library only. Run it with `python3 -I`:

```bash
python3 -I edh-on-aws/desktop/render.py --example --check     # CI: render and check with neutral placeholders
python3 -I edh-on-aws/desktop/render.py --site ~/pai-site.json  # documents for one EDH cluster
```

`terraform -chdir=edh-on-aws/infra test` reads the example output: run `render.py --example` (without `--check`)
before it, in CI and locally; without it, `tests/desktop_software.tftest.hcl` stops at the render precondition.

It writes these files to `edh-on-aws/desktop/build/` (git-ignored):

| File | Content |
|---|---|
| `documents/<key>.json` | The exact document content to send to SSM (`CreateDocument`/`UpdateDocument`, type `Command`, format `JSON`, target type `/AWS::EC2::Instance`) |
| `manifest.json` | For each document: its name, kind, revision (`doc_rev`), SHA-256, size and parameters, and its steps with their revisions and timeouts. Also the release, the setup revision, the expected revision of every stage and add-on, and the SHA-256 of the runtime library (`documents.runtime.library_sha256`) |
| `review/<key>/<step>.sh`, `review/runtime.sh` | Every rendered script, for reading and for tests |

For whoever deploys the documents:
- **Pass the content of `documents/<key>.json` to SSM as it is.** The renderer already checks every document:
  - at most 61,440 bytes;
  - at most 65,536 bytes even if an encoder later escapes `<`, `>` and `&`;
  - no `{{` and no `@@`;
  - no xtrace;
  - `finallyStep` only on the last step.
- **Deploy the runtime library before the documents that read it.** Their first step refuses a library with
  another SHA-256 (exit 69, "an update may be under way").
- **Desktop role.** It needs `ssm:GetDocument` on the runtime library and `ssm:GetParameter` on the settings
  parameter. `AmazonSSMManagedInstanceCore` includes both; custom desktop roles must grant them.
- **The settings parameter** (`settings_parameter` in the site file) must hold JSON with an integer `min_release`.
  The documents refuse a release below it (exit 65), and a desktop refuses any release below the highest one it has
  already run. Write it after the documents.

The rendered documents name no account, Region or instance. Site values come only from the site file.

### The site file

`site.example.json` shows every key with a neutral placeholder. Keep the real file outside the repository. Every
value is non-secret, and the renderer validates each one.

| Key | Meaning | Part of a revision? |
|---|---|---|
| `cluster_id` | The EDH cluster whose desktops the documents accept (`edh:ClusterId`) | no |
| `document_prefix` | The prefix of every document name, for example `<project>-<environment>-edh-<cluster_id>-desktop-` | no |
| `settings_parameter` | The PAI settings parameter that holds `min_release` | no |
| `pai_cli.repository`, `pai_cli.commit` | Where stage `pai` gets the `pai` CLI: an https URL without credentials and a full commit SHA. A caller can never choose them | yes (stage `pai`) |
| `isaac_lab_image.repository`, `.tag` | The ECR repository and tag of this account for `addon-isaaclab-image` (both, or neither) | yes (that add-on) |
| `isaacsim_archive_mirror_s3_uri` | Optional staged copy of the Isaac Sim archive. The pinned SHA-256 still applies, and the desktop role needs `s3:GetObject` on it | no |
| `edh.endpoint`, `edh.tls_pin_sha256` or `edh.ca_bundle_b64`, `edh.region` | The team's EDH settings, written to `/etc/pai/config.json` on every run (the CA bundle as base64 of a PEM file) | no; converged every run |
| `subordinate_ids.base`, `.uid_offset`, `.directory_max_id` | Subordinate ID ranges: `base + (uid - uid_offset) * 65536`, count 65,536, for UIDs from `uid_offset` to `directory_max_id`. The default base 1,048,576 stays clear of the range that Ubuntu gives its first local user | no |
| `image_bake_project` | The EDH project whose desktops `image-prepare` and `image-generalize` accept | no |

## Pins, revisions and releases

`versions.env` holds every version, digest and source. Each key's suffix names its value class, and the renderer
checks it:

| Suffix | Value |
|---|---|
| `_URL` | https URL |
| `_SHA256` | 64 hex digits |
| `_COMMIT` | 40 hex digits |
| `_FINGERPRINT` | 40 upper-case hex digits |
| `_VERSION` | version |
| `_PACKAGES` | list of package names |

A step's revision covers four parts:
- the core prelude and helper (`prelude-core.sh`, `lib/core.py`);
- the pins it declares;
- the site values that change what it installs;
- its body without comments.

Changing a pin therefore re-runs exactly the stages that use it:

| Change | What runs again on the next install |
|---|---|
| The Isaac Sim pin | `isaacsim`, then `isaaclab` (it declares the Isaac Sim pins too) |
| The Isaac Lab tag, commit or extras, or uv | `isaaclab` (uv also `base`) |
| The toolkit version or key | `containers` |
| `pai_cli.commit` in the site file | `pai` |
| `prelude-core.sh` or `lib/core.py` | every stage; each converges quickly |
| `prelude-log.sh`, comments, location-only site values | nothing |

**Release.** Bump `PAI_DESKTOP_RELEASE` with every change of what the documents do. After a security fix, raise the
settings parameter's `min_release` to the new release, so that older document versions are refused on the desktops.
To roll back, publish the old content under a new, higher release.

**The pai CLI lock.** `pai-cli.requirements.txt` is generated from `pyproject.toml` and `pai-cli.requirements.in`
(the command is in its header). Regenerate it whenever `pyproject.toml`'s dependencies change. Stage `pai` reads it
from the checkout at the pinned commit.

## On the desktop

| Path | Owner and mode | Written by |
|---|---|---|
| The current `/opt/isaacsim/<version>` and `/opt/isaaclab/<version>-<rev>` | the desktop owner, not writable by others (root on an image builder and on a desktop prepared for a bake); older trees keep the owner they had | stages; `s70-owner-trees` hands them to the owner |
| `/opt/isaacsim`, `/opt/isaaclab` with their `current` links, `/opt/pai/cli/<commit>-<rev>` with `current` | root, read-only for users | stages |
| `/usr/local/bin/{isaacsim,isaaclab,isaaclab-python,pai-isaaclab-workspace,pai,uv,uvx,pai-ros2-shell}` | root 0755 | stages, add-ons |
| `/etc/profile.d/z50-pai-desktop.sh`, `z90-pai-modules.sh`, `/etc/pai/config.json`, `/etc/pai/containers/storage.conf` | root 0644 | `base`, `pai`, `owner`, `containers` |
| `/var/lib/pai-desktop/` (markers, lease, runs, runtime library) | root 0700 | all |
| `/var/lib/pai-desktop-public/status.json` | root 0644 | every finish step (for desktop users without AWS credentials) |
| `/var/log/pai-desktop/runs/<run>/<step>.log`, `events.jsonl` | root 0600 | all |
| `/var/cache/pai/<owner>/` | owner 0700 | the owner and their tools (local caches, container storage) |

**The desktop owner has full control of their desktop.** The Isaac trees are theirs, and PAI's later installs run code
from them and work on files inside them as root, so an owner can influence root on their own desktop: treat every
desktop owner as an administrator of that desktop, not as an untrusted user. Images are made for other people, so a
bake keeps root-owned trees and `image-generalize` refuses trees that someone else owns.

**One PAI job at a time.** A lease in `/var/lib/pai-desktop/lease.json` covers all the steps of one command. At most
one more job waits for up to 30 minutes. A third job exits 73 at once, so that SSM Agent keeps free workers for
EDH's own commands. Heavy work runs in a transient systemd scope with low CPU and IO weight.

**Proxies.** Proxies that EDH documents in `/etc/environment` are parsed (never sourced) and passed on. Instance
metadata is never reached through a proxy.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Done, skipped or not run |
| 1 | Failed, with the reason in the `FATAL:` line and the summary |
| 64 | A parameter or site value is invalid, or SSM Agent is older than 3.3.2746.0 |
| 65 | Wrong target (not a desktop of this cluster, an unclaimed pool member, not Ubuntu 24.04 x86_64), or a retired release |
| 69 | A prerequisite is missing or failed (the runtime library, a stage, the owner's session) |
| 73 | Gave up waiting in the PAI queue, or the desktop is busy |
| 75 | Retry later: EDH's bootstrap did not finish in time, or the settings parameter could not be read |
| 143 | Cancelled |
| 194 | Reboot request (`image-prepare` only) |

## Tests

`tests/edh/test_desktop_documents.py` covers:
- **Rendering:** every document renders and passes the gates.
- **Revisions:** what changes what.
- **Content:** sizes, parameter patterns and rules, forbidden constructs, no secrets.
- **Shell syntax:** `bash -n` on every rendered script, and `shellcheck` where it is installed.
- **Behaviour:** the Python helper's lease, queue, markers, apt guard, subordinate IDs, status, cancel and logs,
  run against a scratch folder.
