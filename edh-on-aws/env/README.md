# The pai CLI on every EDH desktop (shared `/apps`, environment modules)

PAI maintainers install the `pai` CLI and the PAI Python environments once into EDH's shared `/apps`
file system. Every EDH desktop then has them, with nothing to install per user.

**Users, on any EDH desktop:**

```bash
module load pai          # or, without environment modules: . /apps/pai/current/activate
pai edh login            # once; the CLI keeps and renews your token
```

`module load pai` picks the default version. The EDH settings of the cluster (cluster id, portal URL, TLS pin or
CA bundle) come with it, so `pai edh login` asks only for your user name and password. If `module` does not find
`pai`, run `module use /apps/pai/modulefiles` once, or ask for `z90-pai-modules.sh` (below) in the desktop image.

## One-time setup (an EDH administrator)

Create the shared folder for the PAI maintainers' directory group (here `pai-image-owners`), with the setgid bit
so that everything below it keeps that group:

```bash
sudo install -d -m 2775 -g pai-image-owners /apps/pai
```

That is the only EDH-side step. Optionally, add [`z90-pai-modules.sh`](z90-pai-modules.sh) to `/etc/profile.d/`
in desktop images, so `module load pai` works without `module use`. Desktops need the
`environment-modules` package (or Lmod) for `module`; the `activate` script works without it.

## Sync a version (PAI maintainer)

On an EDH desktop, as yourself (never as root), from a PAI checkout at the commit you want to publish:

```bash
edh-on-aws/env/pai-env-sync.sh           # one command, also on a desktop without pai installed
pai edh env sync                         # the same, when pai is already installed
pai edh env sync --dry-run               # the plan only
pai edh env status --verify              # versions, platforms, default; checks this desktop's environment
```

`sync` installs the checkout's commit as one version, `<pai version>-<short commit>`:

| Path | What |
|---|---|
| `/apps/pai/<version>/src/` | The repository at that commit (`git archive`), with the cluster's EDH settings in its `config.json` |
| `/apps/pai/<version>/<platform>/envs/pai/` | A Python environment with the `pai` CLI, per desktop platform (for example `ubuntu24.04-x86_64`) |
| `/apps/pai/<version>/<platform>/manifest.json` | Written last: commit, Python, packages (`envs/<env>/pai-freeze.txt`) |
| `/apps/pai/<version>/activate` | For desktops without environment modules |
| `/apps/pai/modulefiles/pai/<version>` | The environment module (Tcl; Environment Modules and Lmod) |
| `/apps/pai/current`, `modulefiles/pai/.version` | The default version |

- **Platforms.** A virtual environment works only on the operating system it was built on. Run `sync` once on a
  desktop of each platform your desktops use (Ubuntu 24.04 and Amazon Linux 2023 desktops are two platforms).
  Or build once on a conda-forge Python with `--conda <conda or mamba>`: a `conda-<machine>` environment serves
  every Linux platform of that machine type.
- **Default version.** It moves to a new version once that version is installed for every platform synced
  before, so no desktop platform is left without it. `--set-default` moves it now, `--no-set-default` keeps it.
- **Versions are immutable.** A version is one commit; `sync` refuses a checkout with uncommitted changes, and a
  second `sync` of the same commit and platform changes nothing. `--prune` removes versions beyond the newest two
  (N and N-1) and the default; desktops still using a removed version lose it, so it asks first.
- **Reproducible.** `--constraints /apps/pai/<version>/<platform>/envs/pai/pai-freeze.txt` rebuilds the same
  package versions elsewhere.
- **More environments.** [`environments.json`](environments.json) lists them. `--env pai-arena` adds the Isaac
  Lab Arena evaluation CLI (`module load pai-arena`).
- **What it never writes.** User names, tokens, passwords or AWS profiles. The shared `config.json` gets only the
  cluster id, portal URL, TLS pin or a copy of the CA bundle, and the Region, taken from your own settings
  (`--no-edh-settings` skips them).

Maintainers need Python 3.10 or newer with `venv` on the desktop (Ubuntu 24.04: `python3-venv`; Amazon Linux 2023:
`python3.11`) and pip access to PyPI (or `PIP_INDEX_URL`). `sync` takes a lock, so two maintainers cannot
write at the same time. If a sync is interrupted, the next one cleans up and starts that platform again.
