"""Creates an appearance alert with one Slack or webhook destination, for dogfooding before the UI exists.

Example, which announces new error patterns in the `api` service to a Slack channel:

    manage.py create_appearance_alert --team-id 2 --source logs --name "New api errors" \\
        --filter service_name=exact:api --filter severity_text=exact:error,fatal \\
        --slack-integration-id 123 --slack-channel-id C0123

For a webhook, pass `--webhook` and the URL on stdin, so a URL that carries a credential stays out of
the process list and shell history:

    manage.py create_appearance_alert --team-id 2 --source logs --name "New api errors" \\
        --filter service_name=exact:api --filter severity_text=exact:error,fatal --webhook < hook-url

An alert with no filter announces every new pattern in the project, so it needs `--all-patterns`.
"""

import sys
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from posthog.models.scoping.manager import resolve_effective_team_id

from products.alerts_platform.backend.facade.appearance import create_appearance_alert
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationValidationError,
    AppearanceAlertDestination,
    InvalidPlatformAlertEdit,
    SourceKind,
)

APPEARANCE_SOURCES = (SourceKind.LOGS.value,)


def parse_filter(raw: str) -> dict[str, Any]:
    """`key=operator:value,value`, such as `service_name=exact:api,web`."""
    key, separator, rest = raw.partition("=")
    operator, colon, values = rest.partition(":")
    if not separator or not colon or not key or not values:
        raise CommandError(f"A filter is key=operator:value[,value], not {raw!r}")
    return {"key": key, "operator": operator, "values": values.split(",")}


class Command(BaseCommand):
    help = "Create an appearance alert on the alerts platform, with one Slack or webhook destination."
    stealth_options = ("stdin",)

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, required=True)
        parser.add_argument("--source", choices=APPEARANCE_SOURCES, required=True)
        parser.add_argument("--name", required=True)
        parser.add_argument("--filter", action="append", default=[], dest="filters")
        parser.add_argument("--all-patterns", action="store_true", help="Announce every new pattern, with no filter.")
        parser.add_argument("--slack-integration-id", type=int)
        parser.add_argument("--slack-channel-id")
        parser.add_argument("--webhook", action="store_true", help="Read the webhook URL from stdin.")

    def handle(self, *args: Any, **options: Any) -> None:
        team_id = options["team_id"]
        # A child environment's alert would live on its parent and announce the parent's patterns.
        if (parent_id := resolve_effective_team_id(team_id)) != team_id:
            raise CommandError(f"Team {team_id} is an environment of project {parent_id}. Pass --team-id {parent_id}.")
        if not options["filters"] and not options["all_patterns"]:
            raise CommandError("Pass at least one --filter, or --all-patterns to announce every new pattern.")
        destination = _destination(options, options.get("stdin") or sys.stdin)
        source = SourceKind(options["source"])
        try:
            view = create_appearance_alert(
                team_id=team_id,
                source=source,
                name=options["name"],
                filters=[parse_filter(raw) for raw in options["filters"]],
                destination=destination,
            )
        except (InvalidPlatformAlertEdit, AlertDestinationValidationError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(f"Created appearance alert {view.id}")


def _destination(options: dict[str, Any], stdin: Any) -> AppearanceAlertDestination:
    if options["webhook"] and (options["slack_integration_id"] or options["slack_channel_id"]):
        raise CommandError("Pass --webhook or the Slack flags, not both.")
    if options["webhook"]:
        if not (url := stdin.readline().strip()):
            raise CommandError("--webhook reads the URL from stdin, and stdin was empty.")
        return AppearanceAlertDestination(webhook_url=url)
    if options["slack_integration_id"] and options["slack_channel_id"]:
        return AppearanceAlertDestination(
            slack_workspace_id=options["slack_integration_id"],
            slack_channel_id=options["slack_channel_id"],
        )
    raise CommandError("Pass --webhook, or --slack-integration-id with --slack-channel-id.")
