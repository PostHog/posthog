from __future__ import annotations

import click
from hogli.manifest import get_manifest

from hogli_commands.tasks import _shared

FLOW = ("tasks:setup", "tasks:funnel", "tasks:doctor", "tasks:run", "tasks:logs")
USAGE_WIDTH = 20


@click.command(name="tasks", help="List tasks commands.")
def tasks_help() -> None:
    manifest = get_manifest()
    _shared.echo("Tasks commands, in order:")
    _shared.echo()
    for name in FLOW:
        config = manifest.get_command_config(name)
        if config is None or manifest.is_command_hidden(name):
            continue
        _shared.echo(f"  {f'hogli {name}':<{USAGE_WIDTH}} {config.get('description', '')}")
    _shared.echo()
    _shared.echo("Options: hogli <command> --help")
