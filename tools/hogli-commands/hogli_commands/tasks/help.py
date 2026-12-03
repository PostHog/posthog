from __future__ import annotations

import click
from hogli.manifest import get_manifest

from hogli_commands.tasks import _shared

FLOW = (
    ("tasks:setup", ""),
    ("tasks:funnel", "up"),
    ("tasks:doctor", ""),
    ("tasks:run", "--smoke --wait"),
    ("tasks:logs", "<run-id>"),
)
USAGE_WIDTH = 30


@click.command(name="tasks", help="List tasks commands.")
def tasks_help() -> None:
    manifest = get_manifest()
    _shared.echo("Tasks commands, in order:")
    _shared.echo()
    for name, args in FLOW:
        config = manifest.get_command_config(name)
        if config is None or manifest.is_command_hidden(name):
            continue
        usage = f"hogli {name} {args}".rstrip()
        _shared.echo(f"  {usage:<{USAGE_WIDTH}} {config.get('description', '')}")
    _shared.echo()
    _shared.echo("Options: hogli <command> --help")
