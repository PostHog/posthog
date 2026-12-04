"""Generate agent eval scenarios from recorded MCP tool calls in a PostHog project.

The PostHog key comes from ``POSTHOG_PERSONAL_API_KEY`` (it needs the ``query:read`` scope) so it
never appears in the process list.

The recorded intents and arguments are sent to the model provider through the AI gateway. Outside
the dev stack, set ``AI_GATEWAY_URL=https://ai-gateway.us.posthog.com/v1`` and
``AI_GATEWAY_API_KEY=$(hogli gateway:token)``. The gateway records each request in the project that
owns its credential. The recorded calls stay off that record, which a developer-mode token cannot
ask for. The command refuses that credential unless ``--allow-recorded-prompts`` is passed. Pass
it only for a project whose data may be read in the gateway's developer project.

A generated file is derived from real usage, so ``--out`` must be outside this public repository.
Each intent is text an MCP client recorded: ``run_mcp_evals`` refuses the file until someone has
read it and set ``reviewed: true``. A recorded request can ask for a change, and the run acts with
your server credential, so give it a read-only one.
"""

import os
import asyncio
import tempfile
from pathlib import Path
from typing import cast, get_args
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

import httpx

from products.mcp_analytics.backend.agent_evals.model_client import (
    ModelUnavailable,
    add_allow_recorded_prompts,
    eval_model_client,
)
from products.mcp_analytics.backend.agent_evals.scenario_generation import (
    DEFAULT_DRAFT_MODEL,
    CallSample,
    ModelRejected,
    Outcome,
    QueryFailed,
    fetch_calls,
    format_skipped,
    generate_scenarios,
    make_drafter,
    scenarios_yaml,
)

KEY_ENV = "POSTHOG_PERSONAL_API_KEY"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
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
        add_allow_recorded_prompts(parser)

    def handle(self, *args: object, **options: object) -> None:
        key = os.environ.get(KEY_ENV, "").strip()
        if not key:
            raise CommandError(f"{KEY_ENV} is not set")
        if not (key.isascii() and key.isprintable()):
            # Checked here so the HTTP client never rejects it, because its error would quote the value.
            raise CommandError(f"{KEY_ENV} contains a control character")
        try:
            model_client = eval_model_client(
                "eval_scenario_draft", allow_recorded_prompts=cast(bool, options["allow_recorded_prompts"])
            )
        except ModelUnavailable as unavailable:
            raise CommandError(str(unavailable)) from None
        for name in ("days", "limit", "concurrency"):
            if cast(int, options[name]) <= 0:
                raise CommandError(f"--{name} must be a positive integer")

        sample = CallSample(
            tool=cast(str, options["tool"]),
            outcome=cast(Outcome, options["outcome"]),
            days=cast(int, options["days"]),
            limit=cast(int, options["limit"]),
            property_filters=_properties(cast(list[str], options["property"])),
        )
        host = _host(cast(str, options["host"]))
        out = _writable(cast(Path, options["out"]))
        # Without trust_env a proxy named by the environment would receive the key, in clear for a loopback host.
        with httpx.Client(
            base_url=host,
            headers={"Authorization": f"Bearer {key}"},
            timeout=REQUEST_TIMEOUT_SECONDS,
            trust_env=False,
        ) as client:
            try:
                calls = fetch_calls(client, cast(int, options["project_id"]), sample)
            except QueryFailed as failure:
                raise CommandError(str(failure)) from None
        if not calls:
            raise CommandError("no recorded calls matched; widen --days or relax --property")

        drafter = make_drafter(model_client, cast(str, options["model"]))
        try:
            result = asyncio.run(generate_scenarios(calls, drafter, cast(int, options["concurrency"])))
        except ModelRejected as rejection:
            raise CommandError(str(rejection)) from None
        if not result.scenarios:
            raise CommandError(f"no scenarios kept: {format_skipped(result.skipped)}")

        _write_private(out, scenarios_yaml(result.scenarios))
        self.stdout.write(f"wrote {len(result.scenarios)} scenarios to {out}\n{format_skipped(result.skipped)}")


def _write_private(out: Path, text: str) -> None:
    """Replace the path with a new file only its owner can read.

    Writing into the file already there would show the drafts to anyone who holds it open, and
    would follow a symlink put at the path after it was checked.
    """
    descriptor, temporary = tempfile.mkstemp(dir=out.parent, prefix=f".{out.name}.")
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)
    os.replace(temporary, out)


def _writable(out: Path) -> Path:
    """Checked before any request, because a failed write would lose drafts that were already paid for."""
    # _write_private replaces the last component instead of following it, so only the parent may resolve.
    if (out.parent.resolve() / out.name).is_relative_to(Path(settings.BASE_DIR).resolve()):
        raise CommandError("--out is inside this repository, which is public: write the scenarios outside it")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise CommandError(f"--out cannot be written: {error.strerror}") from None
    if out.is_dir():
        raise CommandError("--out cannot be written: it is a directory")
    if not os.access(out.parent, os.W_OK | os.X_OK) or (out.exists() and not os.access(out, os.W_OK)):
        raise CommandError("--out cannot be written: permission denied")
    return out


def _host(raw: str) -> str:
    try:
        parts = urlsplit(raw)
    except ValueError:
        raise CommandError("--host is not a URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CommandError("--host must be an http or https URL")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK_HOSTS:
        raise CommandError(f"--host must be https, because plain http would send {KEY_ENV} in the clear")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise CommandError(f"--host must have no credentials or query; use {KEY_ENV}")
    return raw


def _properties(raw_properties: list[str]) -> dict[str, str]:
    properties: dict[str, str] = {}
    for raw in raw_properties:
        name, separator, value = raw.partition("=")
        if not separator or not name:
            raise CommandError("--property must look like 'key=value'")
        if name in properties:
            raise CommandError(f"--property {name} is given more than once")
        properties[name] = value
    return properties
