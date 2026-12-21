"""``pai edh tree``: every ``pai edh`` command at a glance, read from the CLI's own definitions.

Local only: it needs no EDH connection and no AWS credentials. The catalog entries under ``run`` come from the
catalog lock this CLI uses, so a team overlay shows its own entries too.
"""

from __future__ import annotations

import json

import click

HELP_WIDTH = 72


def _short_help(cmd: click.Command) -> str:
    return " ".join(cmd.get_short_help_str(limit=HELP_WIDTH).split())


def _options(cmd: click.Command) -> list[str]:
    return sorted({o for p in cmd.params if isinstance(p, click.Option) and not p.hidden
                   for o in p.opts if o.startswith("--") and o not in ("--help", "--json")})


def _arguments(cmd: click.Command) -> list[str]:
    return [p.human_readable_name.upper() for p in cmd.params if isinstance(p, click.Argument)]


def _node(ctx: click.Context, cmd: click.Command, name: str) -> dict:
    node = {"name": name, "help": _short_help(cmd), "arguments": _arguments(cmd), "options": _options(cmd)}
    if isinstance(cmd, click.Group):
        children = []
        for child_name in cmd.list_commands(ctx):
            child = cmd.get_command(ctx, child_name)
            if child is None or child.hidden:
                continue
            children.append(_node(click.Context(child, info_name=child_name, parent=ctx), child, child_name))
        node["commands"] = children
    return node


def _lines(node: dict, prefix: str, with_options: bool, width: int) -> list[str]:
    out = []
    children = node.get("commands", [])
    for i, child in enumerate(children):
        last = i == len(children) - 1
        branch, extend = ("└── ", "    ") if last else ("├── ", "│   ")
        label = " ".join([child["name"], *child["arguments"]])
        text = f"{prefix}{branch}{label}"
        if child["help"]:
            text = f"{text.ljust(width)}  {child['help']}"
        out.append(text.rstrip())
        if with_options and child["options"] and not child.get("commands"):
            out.append(f"{prefix}{extend}    {' '.join(child['options'])}")
        out.extend(_lines(child, prefix + extend, with_options, width))
    return out


def _label_width(node: dict, depth: int = 0) -> int:
    widths = []
    for child in node.get("commands", []):
        label = " ".join([child["name"], *child["arguments"]])
        widths.append(4 * (depth + 1) + len(label))
        widths.append(_label_width(child, depth + 1))
    return max(widths, default=0)


@click.command(name="tree")
@click.option("--options", "with_options", is_flag=True, help="Also list each command's options.")
@click.option("--json", "as_json", is_flag=True, help="Print the tree as one JSON document.")
@click.pass_context
def tree_cmd(ctx, with_options, as_json):
    """Show every pai edh command as a tree, with what it does (local, read only)."""
    group = ctx.parent.command if ctx.parent else None
    if not isinstance(group, click.Group):
        raise click.UsageError("pai edh tree runs only as a pai edh subcommand")
    root = _node(ctx.parent, group, "pai edh")
    if as_json:
        click.echo(json.dumps({"schema": "pai.edh/v1", "command": "tree", "data": root}, indent=2))
        return
    width = min(_label_width(root), 44)
    click.echo("pai edh")
    for line in _lines(root, "", with_options, width):
        click.echo(line)


def register(group: click.Group) -> None:
    """Add ``tree`` to the ``pai edh`` group."""
    group.add_command(tree_cmd)
