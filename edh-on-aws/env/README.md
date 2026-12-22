# A shared pai CLI for every EDH desktop

A team can publish one copy of the `pai` CLI into `/apps`, the folder that EDH shares with every desktop of the
cluster. Desktops of each platform that it is published for load it with `module load pai`, with nothing to install
on each desktop. Nothing on this page has run live yet.

You do not need it to start. Engineers can run `pai` on their own computer, and on a desktop the `pai` stage of
`pai edh desktop install` already puts a CLI into `/opt/pai/cli/<commit>-<revision>`, with the shim
`/usr/local/bin/pai` ([the install's stages](../desktop/README.md#setup-stages)).

The shared copy helps in three cases:

- desktops that cannot run the desktop install, which needs Ubuntu 24.04 on x86_64, such as Amazon Linux 2023
  desktops
- a team that wants one maintained `pai` version for everyone
- the Isaac Lab Arena evaluation CLI, which comes as its own module, `pai-arena`

## Load the shared CLI on a desktop

On a desktop without the desktop install, add the modules folder and load the default version:

```bash
module use /apps/pai/modulefiles
module load pai
```

The cluster's EDH settings come with the module, so signing in asks only for your user name and password:

```bash
pai edh login
```

`module use` lasts for the current shell. Without environment modules, run `. /apps/pai/current/activate` instead of
the two `module` lines.

On a desktop with the desktop install, `pai` is already on your PATH. To use the shared copy there instead, run
`. /apps/pai/current/activate`.

## Create the shared folder

An EDH administrator does this once, on any desktop of the cluster, because `sudo` on an EDH desktop needs EDH
administrator rights. It is the only step that does.

The folder belongs to the group of the people who publish versions, here `pai-image-owners`. That is the same
optional group that [image bakes](../images/pai-isaacsim6/README.md#permissions) use, from section OP-C6 of the setup
runbook, the file that step 4 of the
[one-time setup](../docs/one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh) writes to
`edh-on-aws/infra/build/`. The setgid bit (`2775`) keeps that group on everything below the folder.

```bash
sudo install -d -m 2775 -g pai-image-owners /apps/pai
```

`module` needs the `environment-modules` package or Lmod. The desktop install's base stage adds
`environment-modules`. The `activate` script needs neither.

Optionally, put [`z90-pai-modules.sh`](z90-pai-modules.sh) into `/etc/profile.d/`, so that `module load pai` finds the
module without `module use`. For one user, append it to `~/.bashrc` instead. The desktop install writes its own
`z90-pai-modules.sh`, which adds `/apps/pai/modulefiles` when that folder exists at install time.

## Publish a version

A PAI Toolchain maintainer on your team publishes each version on a desktop, as themselves and never as root.

Prerequisites on that desktop:

- membership in the group that may write to `/apps/pai`
- Python 3.10 or later with `venv`. The desktop install's base stage adds `python3.12-venv`, and on Amazon Linux
  2023 it is the `python3.11` package.
- pip access to PyPI, or `PIP_INDEX_URL`
- a checkout of the repository without uncommitted changes, at the commit you want to publish

On a desktop without `pai`, run `edh-on-aws/env/pai-env-sync.sh` instead of `pai edh env sync` in the steps below.
It takes the same options.

### 1. Review the plan

```bash
pai edh env sync --dry-run
```

### 2. Install the checkout's commit

`sync` installs the commit as one version, named `<pai version>-<short commit>`.

```bash
pai edh env sync
```

The run ends with a line like this one, followed by the default version and the two lines that users run:

```text
installed: pai <version> for <platform> in /apps/pai/<version>
```

### 3. Check the result

This lists the versions, their platforms and the default, and checks this desktop's environment. It exits 9 when a
check fails.

```bash
pai edh env status --verify
```

## How versions are kept

Each version has this layout in `/apps/pai`:

- `/apps/pai/<version>/src/` holds the repository at that commit, with the cluster's EDH settings in its
  `config.json`.
- `/apps/pai/<version>/<platform>/envs/pai/` holds the Python environment with `pai`, per platform, for example
  `ubuntu24.04-x86_64`.
- `/apps/pai/modulefiles/pai/<version>` is the environment module, for Environment Modules and Lmod.
- `/apps/pai/current` is the default version.

A Python environment runs only on the operating system it was built on, so sync once on a desktop of each platform.
`--conda <conda or mamba>` builds one environment for every Linux platform of that CPU type.

The default version moves once the new version exists for every platform synced before. `--set-default` moves it
now, and `--no-set-default` keeps it where it is.

Versions never change. One version is one commit, and a second sync on the same platform installs nothing.
`--prune` removes all versions except the newest two and the default, after it asks.

The shared `config.json` gets the cluster id, portal URL, TLS pin or CA bundle, and Region from your settings, unless
you pass `--no-edh-settings`. It never gets user names, tokens, passwords or AWS profiles.

[`environments.json`](environments.json) lists the further environments. `--env pai-arena` adds the Isaac Lab Arena
evaluation CLI.

A lock stops two syncs at once, and the next sync cleans up after an interrupted one.
