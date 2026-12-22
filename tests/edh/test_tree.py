"""`pai edh tree`: the command tree, read from the CLI's own definitions (offline, no EDH, no AWS)."""

from __future__ import annotations

import json

import click
from click.testing import CliRunner

from pai.commands import edh as edh_commands


def _cli() -> click.Group:
    @click.group()
    def cli():
        pass

    edh_commands.register(cli)
    return cli


def _walk(node, path=()):
    yield path + (node["name"],), node
    for child in node.get("commands", []):
        yield from _walk(child, path + (node["name"],))


def test_tree_lists_every_command_with_its_help():
    cli = _cli()
    result = CliRunner().invoke(cli, ["edh", "tree"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "pai edh"
    text = result.output
    for name in ("desktop", "install", "run", "runs", "artifacts", "catalog", "pipeline", "doctor", "tree"):
        assert f"── {name}" in text, name
    install = next(line for line in lines if "── install NAME" in line)
    assert "Install or update the PAI software" in install
    assert all(len(line) <= 130 for line in lines)


def test_tree_json_holds_every_leaf_command_once_and_options_on_request():
    cli = _cli()
    result = CliRunner().invoke(cli, ["edh", "tree", "--json"])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["schema"] == "pai.edh/v1" and doc["command"] == "tree"
    leaves = [path for path, node in _walk(doc["data"]) if not node.get("commands")]
    assert len(leaves) == len(set(leaves))
    by_path = {" ".join(path[1:]): node for path, node in _walk(doc["data"])}
    assert "--dry-run" in by_path["desktop install"]["options"]
    assert "--help" not in by_path["desktop install"]["options"]
    with_options = CliRunner().invoke(cli, ["edh", "tree", "--options"])
    assert with_options.exit_code == 0 and "--dry-run" in with_options.output
