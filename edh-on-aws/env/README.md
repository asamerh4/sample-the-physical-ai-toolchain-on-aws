# The pai CLI on every EDH desktop (shared `/apps`, environment modules)

Status (2026-12-21): [not tested live](../README.md#validation-status). Nothing on this page has run on a live
cluster yet.

> **Optional.** You do not need this to start. Run `pai` on your own computer. On a desktop, the `pai` stage of
> `pai edh desktop install` already puts a CLI in `/opt/pai/cli/<commit>-<revision>`, with the shim
> `/usr/local/bin/pai` ([PAI desktop software](../desktop/README.md#setup-stages)).

What you get: one shared copy of the `pai` CLI in `/apps`, the folder that EDH (Engineering Development Hub) shares
with every desktop of the cluster. Desktops of each platform that you sync load it with `module load pai`, with
nothing to install on each desktop.

It helps in three cases:

- desktops that cannot run the PAI install, which needs Ubuntu 24.04 on x86_64, such as Amazon Linux 2023 desktops;
- a team that wants one maintained `pai` version for everyone;
- the Isaac Lab Arena evaluation CLI, which comes as its own module, `pai-arena`.

## Use it on a desktop

Environment modules are a tool that adds software to your shell with `module load`. On a desktop without the PAI
install, run:

```bash
# not tested live
module use /apps/pai/modulefiles
module load pai
pai edh login
```

`module load pai` picks the default version. The cluster's EDH settings come with it, so `pai edh login` asks only
for your user name and password. `module use` lasts for the current shell. Without environment modules, run
`. /apps/pai/current/activate` instead of the two `module` lines.

On a desktop with the PAI install, `pai` is already on your PATH. To use the shared copy there instead, run
`. /apps/pai/current/activate`.

## One-time setup (an EDH administrator)

Create the shared folder once, on any desktop of the cluster. In EDH, `sudo` on a desktop needs EDH administrator
rights. Give the folder to the group of the people who publish versions, here `pai-image-owners`, an optional group
of runbook step OP-C6. It is the same group as for [image bakes](../images/pai-isaacsim6/README.md#permissions). The
setgid bit (`2775`) keeps that group on everything below the folder.

```bash
sudo install -d -m 2775 -g pai-image-owners /apps/pai     # not tested live
```

That is the only step that needs administrator rights. Two optional details:

- `module` needs the `environment-modules` package or Lmod. The PAI install's base stage adds `environment-modules`.
  The `activate` script needs neither.
- [`z90-pai-modules.sh`](z90-pai-modules.sh) in `/etc/profile.d/` lets `module load pai` find the module without
  `module use`. For one user, append it to `~/.bashrc`. The PAI install writes its own `z90-pai-modules.sh`, which
  adds `/apps/pai/modulefiles` when that folder exists at install time.

## Sync a version (PAI maintainer)

Run it on a desktop, as yourself, never as root. You need to be in the group above, which may write to `/apps/pai`.
Use a PAI checkout without uncommitted changes, at the commit you want to publish.

```bash
# not tested live
pai edh env sync --dry-run               # the plan only
pai edh env sync                         # install the checkout's commit
pai edh env status --verify              # versions, platforms, default; checks this desktop's environment
```

On a desktop without `pai`, run `edh-on-aws/env/pai-env-sync.sh` instead of `pai edh env sync`. It takes the same
options.

`sync` installs the checkout's commit as one version, named `<pai version>-<short commit>`. At the end, it prints a
line such as `installed: pai <version> for <platform> in /apps/pai/<version>`, the default version, and the two lines
that users run. `status --verify` exits 9 when a check fails.

| Path | What it holds |
|---|---|
| `/apps/pai/<version>/src/` | The repository at that commit, with the cluster's EDH settings in its `config.json` |
| `/apps/pai/<version>/<platform>/envs/pai/` | The Python environment with `pai`, per platform, for example `ubuntu24.04-x86_64` |
| `/apps/pai/modulefiles/pai/<version>` | The environment module, for Environment Modules and Lmod |
| `/apps/pai/current` | The default version |

- **One platform per sync.** A Python environment runs only on the operating system it was built on, so sync on a
  desktop of each platform. `--conda <conda or mamba>` builds one environment for every Linux platform of that CPU
  type.
- **The default version** moves once the new version exists for every platform synced before. `--set-default` moves
  it now, and `--no-set-default` keeps it.
- **Versions never change.** One version is one commit, and a second sync on the same platform installs nothing.
  `--prune` removes all versions except the newest two and the default, after it asks.
- **Settings, never secrets.** The shared `config.json` gets the cluster id, portal URL, TLS pin or CA bundle, and
  Region from your settings, unless you pass `--no-edh-settings`. It never gets user names, tokens, passwords or AWS
  profiles.
- **More environments.** [`environments.json`](environments.json) lists them. `--env pai-arena` adds the Isaac Lab
  Arena evaluation CLI.

You need Python 3.10 or newer with `venv`. The PAI install's base stage adds `python3.12-venv`; on Amazon Linux 2023,
it is the `python3.11` package. You also need pip access to PyPI, or `PIP_INDEX_URL`. A lock stops two syncs at once,
and the next sync cleans up after an interrupted one.

## Next

- [Get a GPU desktop with Isaac Sim and Isaac Lab](../docs/gpu-desktop.md)
- [PAI desktop software: the install's stages](../desktop/README.md)
- [Bake a desktop image (optional)](../images/pai-isaacsim6/README.md)
