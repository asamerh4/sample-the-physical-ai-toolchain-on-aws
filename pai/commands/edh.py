"""`pai edh`: use an existing EDH (Engineering Development Hub) cluster from the pai CLI.

The group is optional. Its subcommands live in ``pai/edh/cmd_<name>.py``; each
module exposes ``register(group: click.Group)``. Registration follows the
pai/cli.py contract: a module that cannot be imported is skipped, so the group
still loads (set PAI_EDH_DEBUG=1 to see why a module was skipped).

This module imports only click and the standard library, which keeps `pai --help`
fast; boto3 is imported only by the functions that call AWS.
"""

from __future__ import annotations

import importlib
import os
import pkgutil

import click

_registered = False


@click.group(name="edh")
@click.option("--cluster-id", default=None, metavar="ID",
              help="EDH cluster id (default: edh.clusterId in config.json or PAI_EDH_CLUSTER).")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Print one JSON document per command (same as PAI_EDH_OUTPUT=json).")
@click.pass_context
def edh_group(ctx, cluster_id, as_json):
    """Use an existing EDH cluster: GPU desktops, sharing, Batch and EKS jobs and software.

    \b
    First steps:
      pai edh init --cluster-id <cluster_id> once per team: the team's EDH settings
      pai edh login                          sign in once; the CLI keeps a scoped token
      pai edh desktop create isaac01 --install
                                             a GPU desktop (workday availability) with the PAI software
      pai edh desktop connect isaac01        open it in the Amazon DCV client
      pai edh catalog                        the training jobs you can run here
      pai edh run gpu-check --watch          a first job through EDH's Batch front door
    """
    ctx.ensure_object(dict)
    if cluster_id:
        ctx.obj.setdefault("cluster_id", cluster_id)
    if as_json or os.environ.get("PAI_EDH_OUTPUT", "").strip().lower() == "json":
        ctx.obj["json"] = True


def _subcommand_modules():
    """Names of the pai.edh.cmd_* modules, sorted (empty when pai.edh is absent)."""
    try:
        package = importlib.import_module("pai.edh")
    except ImportError:
        return []
    return sorted(m.name for m in pkgutil.iter_modules(package.__path__) if m.name.startswith("cmd_"))


def register_subcommands(group: click.Group) -> None:
    """Import every pai/edh/cmd_<name>.py and call its register(group).

    A module that cannot be imported is skipped, so the rest of `pai` keeps working: silently for a missing
    dependency (as pai/cli.py does), with a one-line warning for any other error in the module.
    """
    for name in _subcommand_modules():
        try:
            module = importlib.import_module(f"pai.edh.{name}")
        except ImportError as exc:
            if os.environ.get("PAI_EDH_DEBUG"):
                click.echo(f"pai edh: skipped {name}: {exc}", err=True)
            continue
        except Exception as exc:  # noqa: BLE001 - a broken optional module must not break `pai`
            click.echo(f"pai edh: skipped {name}: {type(exc).__name__}: {exc}", err=True)
            continue
        register = getattr(module, "register", None)
        if callable(register):
            register(group)


def register(cli: click.Group) -> None:
    """Register the `edh` group (and its subcommands) on the pai CLI."""
    global _registered
    if not _registered:
        register_subcommands(edh_group)
        _registered = True
    cli.add_command(edh_group)
