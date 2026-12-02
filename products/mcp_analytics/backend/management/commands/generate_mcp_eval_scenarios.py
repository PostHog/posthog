"""Generate agent eval scenarios from recorded MCP tool calls in a PostHog project.

The PostHog key comes from ``POSTHOG_PERSONAL_API_KEY`` (it needs the ``query:read`` scope) so it
never appears in the process list.

The recorded intents and arguments are sent to the model provider, so run this only on a project
whose data may go there. A generated file is derived from real usage: do not commit it to this
public repository.
"""

import os
import asyncio
from pathlib import Path
from typing import cast, get_args
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

import httpx
import anthropic

from products.mcp_analytics.backend.agent_evals.scenario_generation import (
    DEFAULT_DRAFT_MODEL,
    CallSample,
    Outcome,
    QueryFailed,
    fetch_calls,
    format_generation_summary,
    generate_scenarios,
    make_drafter,
    scenarios_yaml,
)

KEY_ENV = "POSTHOG_PERSONAL_API_KEY"
REQUEST_TIMEOUT_SECONDS = 120


class Command(BaseCommand):
    help = "Generate agent eval scenarios from recorded MCP tool calls and write them as YAML."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--project-id", type=int, required=True, help="The project that recorded the calls.")
        parser.add_argument("--tool", required=True, help="Sample calls to this tool.")
        parser.add_argument("--out", type=Path, required=True, help="Where to write the YAML scenarios.")
        parser.add_argument("--host", default="https://us.posthog.com")
        parser.add_argument("--days", type=int, default=7)
        parser.add_argument("--limit", type=int, default=50)
        parser.add_argument("--outcome", choices=get_args(Outcome), default="failed")
        parser.add_argument(
            "--property",
            action="append",
            default=[],
            help="Only calls whose event property equals 'key=value'. Repeatable.",
        )
        parser.add_argument("--model", default=DEFAULT_DRAFT_MODEL)
        parser.add_argument("--concurrency", type=int, default=4)

    def handle(self, *args: object, **options: object) -> None:
        key = os.environ.get(KEY_ENV, "").strip()
        if not key:
            raise CommandError(f"{KEY_ENV} is not set")
        if not (key.isascii() and key.isprintable()):
            # Checked here so the HTTP client never rejects it, because its error would quote the value.
            raise CommandError(f"{KEY_ENV} contains a control character")
        if not settings.ANTHROPIC_API_KEY:
            raise CommandError("ANTHROPIC_API_KEY is not set")
        for name in ("days", "limit", "concurrency"):
            if cast(int, options[name]) <= 0:
                raise CommandError(f"--{name} must be a positive integer")

        sample = CallSample(
            tool=cast(str, options["tool"]),
            outcome=cast(Outcome, options["outcome"]),
            days=cast(int, options["days"]),
            limit=cast(int, options["limit"]),
            properties=_properties(cast(list[str], options["property"])),
        )
        client = httpx.Client(
            base_url=_host(cast(str, options["host"])),
            headers={"Authorization": f"Bearer {key}"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        try:
            calls = fetch_calls(client, cast(int, options["project_id"]), sample)
        except QueryFailed as failure:
            raise CommandError(str(failure)) from None
        if not calls:
            raise CommandError("no recorded calls matched; widen --days or relax --property")

        drafter = make_drafter(
            anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY), cast(str, options["model"])
        )
        result = asyncio.run(generate_scenarios(calls, drafter, cast(int, options["concurrency"])))
        out = cast(Path, options["out"])
        if not result.scenarios:
            raise CommandError(f"no scenarios kept. {format_generation_summary(result, out)}")

        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(scenarios_yaml(result.scenarios))
        self.stdout.write(format_generation_summary(result, out))


def _host(raw: str) -> str:
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CommandError("--host must be an http or https URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise CommandError(f"--host must have no credentials or query; use {KEY_ENV}")
    return raw


def _properties(raw_properties: list[str]) -> dict[str, str]:
    properties: dict[str, str] = {}
    for raw in raw_properties:
        name, separator, value = raw.partition("=")
        if not separator or not name:
            raise CommandError("--property must look like 'key=value'")
        properties[name] = value
    return properties
