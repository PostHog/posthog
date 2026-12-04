import io
import json
import asyncio
import logging
import tempfile
import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

import httpx
import anthropic
from anthropic.types import ToolParam
from mcp.types import CallToolResult, ImageContent, ListToolsResult, TextContent, Tool
from parameterized import parameterized

from products.mcp_analytics.backend.agent_evals import runner
from products.mcp_analytics.backend.agent_evals.agent_loop import AgentTrial, ToolOutcome, TrialDeps, TrialUsage
from products.mcp_analytics.backend.agent_evals.model_client import ModelUnavailable, eval_model_client
from products.mcp_analytics.backend.agent_evals.runner import RunConfig, UnknownTools, UnusableTools, tool_result_text
from products.mcp_analytics.backend.agent_evals.scenarios import Scenario
from products.mcp_analytics.backend.management.commands.run_mcp_evals import _headers, _url

SCENARIO = Scenario(
    id="flags-list-active", intent="List all our active feature flags.", success_criteria="Returns the flags."
)
CONFIG = RunConfig(
    suite="flags",
    url="http://localhost:8787/mcp/cap-secret",
    headers={},
    scenarios=(SCENARIO,),
    trials=1,
    concurrency=1,
    model="claude-opus-5-5",
    effort="medium",
    max_turns=3,
)
SERVER_URL = "https://mcp.example.com/mcp/cap-secret"
API_KEY, SHORT_KEY, TOKEN = "key-12345678", "s3cr3t7", "tok-s3cr3t7-456"
CREDENTIAL_HEADERS = {
    "x-posthog-project-id": "2",
    "User-Agent": "eval runner a",
    "X-Api-Key": API_KEY,
    "X-Short-Key": SHORT_KEY,
    "Authorization": f"Bearer {TOKEN}",
    "Proxy-Authorization": "Basic  pxy-credential",
    "X-Empty": "",
}
ANSWERED = AgentTrial(
    scenario_id=SCENARIO.id,
    trial=1,
    outcome="answered",
    final_text="Two flags.",
    tool_calls=(),
    turns=1,
    usage=TrialUsage(),
    duration_ms=5,
)


class TestRunnerBoundaries(SimpleTestCase):
    @parameterized.expand(
        [
            ("as_configured", "401 for https://mcp.example.com/mcp/cap-secret", "401 for https://mcp.example.com"),
            (
                "quoted_differently",
                "401 for 'HTTPS://MCP.Example.com:443/mcp/cap%2Dsecret'",
                "401 for 'https://MCP.Example.com:443'",
            ),
            ("header_value", f"rejected X-Api-Key {API_KEY}", "rejected X-Api-Key [redacted]"),
            ("credential_with_its_scheme", f"rejected Bearer {TOKEN}", "rejected [redacted]"),
            # The token holds the short key, which must not break it up.
            ("credential_without_its_scheme", f"invalid token {TOKEN}", "invalid token [redacted]"),
            ("a_short_credential", f"rejected X-Short-Key {SHORT_KEY}", "rejected X-Short-Key [redacted]"),
            ("a_credential_after_two_spaces", "proxy rejected pxy-credential", "proxy rejected [redacted]"),
            ("a_malformed_url", "upstream http://[oops failed", "upstream [redacted] failed"),
            (
                "a_backslashed_path",
                r"GET https://mcp.example.com\mcp\cap-secret failed",
                "GET https://mcp.example.com failed",
            ),
            (
                "a_public_header_value",
                "status 2 on a retry from eval runner a",
                "status 2 on a retry from eval runner a",
            ),
        ]
    )
    def test_recorded_failures_carry_neither_a_path_nor_a_header_value(
        self, _name: str, message: str, expected: str
    ) -> None:
        config = dataclasses.replace(CONFIG, url=SERVER_URL, headers=CREDENTIAL_HEADERS)

        assert runner.describe_failure(ConnectionError(message), config) == expected

    def test_transport_logs_stay_quiet_during_a_run(self) -> None:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)

        with runner.quiet_transport_logs():
            logging.getLogger("mcp.client.streamable_http").error("POST https://mcp.example.com/mcp/cap-secret failed")

        assert stream.getvalue() == ""
        assert logging.getLogger("mcp").level == logging.NOTSET

    @parameterized.expand(
        [
            (
                "userinfo_and_path_are_dropped",
                "https://user:secret@mcp.example.com/mcp/cap-secret",
                "https://mcp.example.com",
            ),
            ("the_port_is_kept", "http://localhost:8787/mcp", "http://localhost:8787"),
            ("ipv6_keeps_its_brackets", "http://[::1]:8787/mcp", "http://[::1]:8787"),
        ]
    )
    def test_the_report_records_only_the_server_origin(self, _name: str, url: str, expected: str) -> None:
        assert runner.server_origin(url) == expected

    @parameterized.expand(
        [
            ("query", "https://mcp.example.com/mcp?token=abc"),
            ("userinfo", "https://u:p@mcp.example.com/mcp"),
            ("fragment", "https://mcp.example.com/mcp#k"),
            ("not_http", "ftp://mcp.example.com/mcp"),
            ("a_port_out_of_range", "https://mcp.example.com:99999/mcp"),
            ("port_zero", "https://mcp.example.com:0/mcp"),
            ("unparseable", "http://[oops/mcp"),
        ]
    )
    def test_a_url_that_could_carry_credentials_is_rejected(self, _name: str, url: str) -> None:
        with self.assertRaises(CommandError):
            _url(url)

    @parameterized.expand(
        [
            ("the_token_becomes_a_bearer_header", [], "tok", {"Authorization": "Bearer tok"}),
            ("an_explicit_authorization_wins", ["authorization: Basic x"], "tok", {"authorization": "Basic x"}),
            ("values_are_trimmed", ["x-posthog-project-id:  2 "], None, {"x-posthog-project-id": "2"}),
        ]
    )
    def test_headers(self, _name: str, raw: list[str], token: str | None, expected: dict[str, str]) -> None:
        assert _headers(raw, token) == expected

    @parameterized.expand(
        [
            ("no_separator", "x-posthog-project-id"),
            ("empty_name", ": 2"),
            ("control_character", "X-Api-Key: a\rb"),
            ("a_cookie", "cookie: session=abc; theme=1"),
        ]
    )
    def test_a_malformed_header_is_rejected(self, _name: str, raw: str) -> None:
        with self.assertRaises(CommandError):
            _headers([raw], None)

    @parameterized.expand(
        [
            (
                "text_parts_join_by_line",
                CallToolResult(content=[TextContent(type="text", text="a"), TextContent(type="text", text="b")]),
                "a\nb",
            ),
            (
                "media_is_described_not_inlined",
                CallToolResult(content=[ImageContent(type="image", data="aGk=", mimeType="image/png")]),
                "[image image/png, 4 base64 characters]",
            ),
            (
                "structured_content_fills_an_empty_result",
                CallToolResult(content=[], structuredContent={"count": 2}),
                '{"count": 2}',
            ),
        ]
    )
    def test_tool_result_text(self, _name: str, result: CallToolResult, expected: str) -> None:
        assert tool_result_text(result) == expected


class _EmptyCatalog:
    async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
        return ListToolsResult(tools=[])


def _session(fail_on: str):
    @asynccontextmanager
    async def session(config: RunConfig) -> AsyncIterator[tuple[_EmptyCatalog, None]]:
        if fail_on == "open":
            raise ExceptionGroup(
                "unhandled errors in a TaskGroup", [ConnectionError(f"connection refused: {config.url}")]
            )
        yield _EmptyCatalog(), None
        if fail_on == "close":
            raise ConnectionError("stream closed")

    return session


class TestTrialFailureBoundary(SimpleTestCase):
    @parameterized.expand(
        [
            ("a_teardown_failure_keeps_the_finished_trial", "close", ("answered", None)),
            (
                "an_open_failure_is_an_mcp_error_with_the_real_cause_and_no_token",
                "open",
                ("mcp_error", "connection refused: http://localhost:8787"),
            ),
        ]
    )
    def test_a_session_failure_stays_inside_its_trial(self, _name: str, fail_on: str, expected: tuple) -> None:
        async def fake_run_trial(*args: object) -> AgentTrial:
            return ANSWERED

        with patch.object(runner, "_mcp_session", _session(fail_on)), patch.object(runner, "run_trial", fake_run_trial):
            trial = asyncio.run(runner._run_scenario(CONFIG, None, [], [], SCENARIO, 1))  # type: ignore[arg-type]

        assert (trial.outcome, trial.error) == expected

    def test_session_setup_and_teardown_share_the_tool_call_timeout(self) -> None:
        seen: dict[str, object] = {}

        @asynccontextmanager
        async def transport(url: str, **kwargs: object) -> AsyncIterator[None]:
            seen.update(kwargs)
            if url:
                raise ConnectionError("refused")
            yield

        with patch.object(runner, "streamablehttp_client", transport):
            trial = asyncio.run(runner._run_scenario(CONFIG, None, [], [], SCENARIO, 1))  # type: ignore[arg-type]

        assert trial.outcome == "mcp_error"
        assert (seen["timeout"], seen["sse_read_timeout"]) == (runner.TOOL_CALL_TIMEOUT, runner.TOOL_CALL_TIMEOUT)


class _Catalog:
    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names

    async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
        return ListToolsResult(tools=[Tool(name=name, inputSchema={"type": "object"}) for name in self.names])


def _task_group_session(names: tuple[str, ...]):
    @asynccontextmanager
    async def session(config: RunConfig) -> AsyncIterator[tuple[_Catalog, None]]:
        try:
            yield _Catalog(names), None
        except Exception as error:
            # The real transport runs in an anyio task group, which wraps whatever its body raises.
            raise ExceptionGroup("unhandled errors in a TaskGroup", [error]) from None

    return session


class TestToolAllowlist(SimpleTestCase):
    def _run(self, allowlist: tuple[str, ...] | None) -> tuple[tuple[str, ...], list[str]]:
        offered: list[str] = []

        async def fake_run_scenario(config: RunConfig, client: object, system: object, tools: list, *args: object):
            offered.extend(tool["name"] for tool in tools)
            return ANSWERED

        config = dataclasses.replace(CONFIG, tool_allowlist=allowlist)
        session = _task_group_session(("exec-read", "exec-write", "projects-get"))
        with patch.object(runner, "_mcp_session", session), patch.object(runner, "_run_scenario", fake_run_scenario):
            report = asyncio.run(runner.run_agent_evals(config, None))  # type: ignore[arg-type]
        return report.tool_names, offered

    @parameterized.expand(
        [
            ("no_allowlist_offers_every_tool", None, ("exec-read", "exec-write", "projects-get")),
            ("an_allowlist_offers_only_its_tools", ("exec-read",), ("exec-read",)),
        ]
    )
    def test_the_agent_is_offered_and_the_report_records_the_allowed_tools(
        self, _name: str, allowlist: tuple[str, ...] | None, expected: tuple[str, ...]
    ) -> None:
        recorded, offered = self._run(allowlist)

        assert recorded == expected
        assert tuple(offered) == expected

    def test_every_requested_tool_the_server_does_not_list_is_named(self) -> None:
        with self.assertRaisesMessage(UnknownTools, "tools the server does not list: exec, nope"):
            self._run(("exec-read", "nope", "exec"))

    def test_a_call_to_a_tool_the_agent_was_not_offered_never_reaches_the_server(self) -> None:
        reached: list[str] = []

        class Session(_Catalog):
            async def call_tool(self, name: str, *args: object, **kwargs: object) -> CallToolResult:
                reached.append(name)
                return CallToolResult(content=[TextContent(type="text", text="ok")])

        @asynccontextmanager
        async def session(config: RunConfig) -> AsyncIterator[tuple[Session, None]]:
            yield Session(("exec-read", "exec-write")), None

        outcomes: list[ToolOutcome] = []

        async def fake_run_trial(scenario: Scenario, trial: int, max_turns: int, deps: TrialDeps) -> AgentTrial:
            outcomes.extend([await deps.call_tool("exec-write", {}), await deps.call_tool("exec-read", {})])
            return ANSWERED

        offered: list[ToolParam] = [{"name": "exec-read", "description": "", "input_schema": {"type": "object"}}]
        with patch.object(runner, "_mcp_session", session), patch.object(runner, "run_trial", fake_run_trial):
            asyncio.run(runner._run_scenario(CONFIG, None, [], offered, SCENARIO, 1))  # type: ignore[arg-type]

        assert reached == ["exec-read"]
        assert [outcome.is_error for outcome in outcomes] == [True, False]

    @parameterized.expand(
        [
            ("a_credential", f"2 flags for {TOKEN}", "2 flags for [redacted]"),
            ("a_short_credential", f"key {SHORT_KEY} accepted", "key [redacted] accepted"),
            ("the_endpoint_path", f"Endpoint failed: {SERVER_URL}", "Endpoint failed: https://mcp.example.com"),
            (
                "the_endpoint_quoted_differently",
                "see HTTPS://MCP.Example.com:443/mcp/cap%2Dsecret",
                "see https://MCP.Example.com:443",
            ),
            ("a_link_to_another_host", "see https://us.posthog.com/project/2/flags", None),
            ("a_link_to_another_port", "see https://mcp.example.com:8010/project/2/flags", None),
            (
                "a_link_joined_to_the_endpoint",
                f"https://us.posthog.com/a,{SERVER_URL}",
                "https://us.posthog.com/a,https://mcp.example.com",
            ),
            (
                "the_endpoint_with_a_trailing_dot",
                f"see {SERVER_URL.replace('com', 'com.')}",
                "see https://mcp.example.com.",
            ),
            (
                "the_endpoint_with_an_encoded_host",
                "see https://mcp.exampl%65.com/mcp/cap-secret",
                "see https://mcp.exampl%65.com",
            ),
            (
                "the_endpoint_with_an_empty_port",
                "see https://mcp.example.com:/mcp/cap-secret",
                "see https://mcp.example.com:",
            ),
            ("the_endpoint_in_backticks", f"`{SERVER_URL}`", "`https://mcp.example.com`"),
            (
                "the_endpoint_port_under_another_scheme",
                "see http://mcp.example.com:443/mcp/cap-secret",
                "see http://mcp.example.com:443",
            ),
            ("a_malformed_url", "see http://[oops", "see [redacted]"),
            ("the_endpoint_backslashed", r"see https://mcp.example.com\mcp\cap-secret", "see https://mcp.example.com"),
            (
                "the_endpoint_in_fullwidth",
                "see https://\uff4dcp.example.com/mcp/cap-secret",
                "see https://\uff4dcp.example.com",
            ),
            ("a_link_to_port_zero", "see https://mcp.example.com:0/project/2", None),
            ("the_endpoint_path_alone", "Cannot POST /mcp/cap-secret/extra", "Cannot POST [redacted]/extra"),
            (
                "the_endpoint_under_another_name_for_the_server",
                "see http://localhost:8787/mcp/cap-secret/flags/1",
                "see http://localhost:8787[redacted]/flags/1",
            ),
            (
                "the_endpoint_path_percent_encoded",
                "at mcp.example.com%2Fmcp%2Fcap-secret",
                "at mcp.example.com[redacted]",
            ),
            ("a_public_endpoint_path", "docs at /mcp and /mcp/tools", None, "https://mcp.example.com/mcp"),
            (
                "the_endpoint_path_decoded",
                "Cannot POST /mcp/cap secret",
                "Cannot POST [redacted]",
                SERVER_URL[:-7] + "%20secret",
            ),
            ("the_endpoint_path_with_escaped_slashes", r'{"at": "\/mcp\/cap-secret"}', '{"at": "[redacted]"}'),
        ]
    )
    def test_a_credential_a_tool_returns_never_reaches_the_agent(
        self, _name: str, text: str, expected: str | None, url: str = SERVER_URL
    ) -> None:
        class Session(_Catalog):
            async def call_tool(self, name: str, *args: object, **kwargs: object) -> CallToolResult:
                return CallToolResult(content=[TextContent(type="text", text=text)])

        @asynccontextmanager
        async def session(config: RunConfig) -> AsyncIterator[tuple[Session, None]]:
            yield Session(("exec-read",)), None

        outcomes: list[ToolOutcome] = []

        async def fake_run_trial(scenario: Scenario, trial: int, max_turns: int, deps: TrialDeps) -> AgentTrial:
            outcomes.append(await deps.call_tool("exec-read", {}))
            return ANSWERED

        config = dataclasses.replace(CONFIG, url=url, headers=CREDENTIAL_HEADERS)
        offered: list[ToolParam] = [{"name": "exec-read", "description": "", "input_schema": {"type": "object"}}]
        with patch.object(runner, "_mcp_session", session), patch.object(runner, "run_trial", fake_run_trial):
            asyncio.run(runner._run_scenario(config, None, [], offered, SCENARIO, 1))  # type: ignore[arg-type]

        assert [outcome.text for outcome in outcomes] == [expected or text]

    def test_a_credential_in_the_catalog_reaches_neither_the_agent_nor_the_report(self) -> None:
        class Catalog:
            async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
                leaf = {"default": API_KEY, "examples": [SHORT_KEY], "maxLength": 64}
                schema = {"type": "object", "properties": {"name": leaf}}
                tool = Tool(name="exec-read", description=f"Connected with {TOKEN}", inputSchema=schema)
                return ListToolsResult(tools=[tool])

        @asynccontextmanager
        async def session(config: RunConfig) -> AsyncIterator[tuple[Catalog, str]]:
            yield Catalog(), f"Served from {SERVER_URL}"

        sent: list[object] = []

        async def fake_run_scenario(config: RunConfig, client: object, system: object, tools: object, *args: object):
            sent.extend([system, tools])
            return ANSWERED

        config = dataclasses.replace(CONFIG, url=SERVER_URL, headers=CREDENTIAL_HEADERS)
        with patch.object(runner, "_mcp_session", session), patch.object(runner, "_run_scenario", fake_run_scenario):
            report = asyncio.run(runner.run_agent_evals(config, None))  # type: ignore[arg-type]

        carried = json.dumps(sent) + report.to_json()
        assert [secret for secret in (API_KEY, SHORT_KEY, TOKEN, "cap-secret") if secret in carried] == []
        assert report.tool_names == ("exec-read",)
        assert '"properties": {"name": {"default": "[redacted]"' in carried
        assert '"maxLength": 64' in carried

    @parameterized.expand(
        [("a_tool_name", "read", "exec-[redacted]"), ("a_nested_argument_name", "token", "api_[redacted]")]
    )
    def test_a_name_the_agent_must_send_back_stops_the_run_when_it_quotes_a_header_value(
        self, _name: str, header_value: str, named: str
    ) -> None:
        class Catalog:
            async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
                schema = {"type": "object", "properties": {"name": {"properties": {"api_token": {}}}}}
                # The second name is what the first one redacts to, so only a per-name comparison catches it.
                names = ("exec-read", "exec-[redacted]")
                return ListToolsResult(tools=[Tool(name=name, inputSchema=schema) for name in names])

        @asynccontextmanager
        async def session(config: RunConfig) -> AsyncIterator[tuple[Catalog, None]]:
            yield Catalog(), None

        config = dataclasses.replace(CONFIG, headers={"X-Mode": header_value})
        with patch.object(runner, "_mcp_session", session), self.assertRaisesMessage(UnusableTools, named):
            asyncio.run(runner.run_agent_evals(config, None))  # type: ignore[arg-type]


GATEWAY = {"AI_GATEWAY_URL": "https://gateway.example.com/v1", "AI_GATEWAY_API_KEY": "phs_invented"}


class TestTrialTrace(SimpleTestCase):
    def test_every_turn_of_a_trial_shares_one_trace_and_trials_do_not(self) -> None:
        sent: list[str] = []

        class Stream:
            async def get_final_message(self) -> None:
                return None

        class Messages:
            @asynccontextmanager
            async def stream(self, **request: Any) -> AsyncIterator[Stream]:
                sent.append(request["extra_headers"]["X-PostHog-Trace-Id"])
                yield Stream()

        async def two_turns(scenario: Scenario, trial: int, max_turns: int, deps: TrialDeps) -> AgentTrial:
            await deps.create_message([])
            await deps.create_message([])
            return ANSWERED

        client = cast(anthropic.AsyncAnthropic, SimpleNamespace(messages=Messages()))
        with (
            patch.object(runner, "_mcp_session", _task_group_session(())),
            patch.object(runner, "run_trial", two_turns),
        ):
            for trial in (1, 2):
                asyncio.run(runner._run_scenario(CONFIG, client, [], [], SCENARIO, trial))

        assert sent[0] == sent[1] and sent[2] == sent[3]
        assert sent[0] != sent[2]


class TestEvalModelClient(SimpleTestCase):
    @parameterized.expand(
        [("over_https", "https://gateway.example.com/v1"), ("in_clear_on_this_machine", "http://localhost:8080/v1")]
    )
    def test_a_request_carries_only_the_gateway_key_and_asks_to_stay_off_the_gateway_record(
        self, _name: str, url: str
    ) -> None:
        sent: list[httpx.Headers] = []

        def gateway(request: httpx.Request) -> httpx.Response:
            sent.append(request.headers)
            return httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": ""}})

        with (
            override_settings(AI_GATEWAY_URL=url, AI_GATEWAY_API_KEY="phs_invented"),
            # The SDK reads this variable, and a developer shell often holds one for another endpoint.
            patch.dict("os.environ", {"ANTHROPIC_AUTH_TOKEN": "ambient-invented"}),
            self.assertRaises(anthropic.AuthenticationError),
        ):
            client = eval_model_client("eval_agent").with_options(
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(gateway)), max_retries=0
            )
            asyncio.run(client.messages.create(model="m", max_tokens=1, messages=[{"role": "user", "content": "x"}]))

        [headers] = sent
        assert (
            headers.get("authorization"),
            headers["x-api-key"],
            headers["x-posthog-privacy-mode"],
            headers["x-posthog-product"],
        ) == (None, "phs_invented", "true", "mcp_analytics")

    @override_settings(**{**GATEWAY, "AI_GATEWAY_API_KEY": "phe_invented"})
    def test_a_credential_that_records_prompts_is_refused_until_the_caller_accepts_the_record(self) -> None:
        with self.assertRaisesMessage(ModelUnavailable, "--allow-recorded-prompts"):
            eval_model_client("eval_agent")

        eval_model_client("eval_agent", allow_recorded_prompts=True)


class TestRunCommandGateway(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_gateway", "", {}, "AI_GATEWAY_URL and AI_GATEWAY_API_KEY must be configured"),
            ("a_credential_that_records_prompts", "phe_invented", {}, "--allow-recorded-prompts"),
            ("that_credential_accepted_then_the_next_check", "phe_invented", {"allow_recorded_prompts": True, "trials": 0}, "--trials must be a positive integer"),
        ]
    )  # fmt: skip
    def test_the_gateway_is_checked_before_the_command_reads_or_contacts_anything(
        self, _name: str, key: str, options: dict[str, object], message: str
    ) -> None:
        gateway = {**GATEWAY, "AI_GATEWAY_API_KEY": key} if key else {"AI_GATEWAY_URL": "", "AI_GATEWAY_API_KEY": ""}
        with override_settings(**gateway), self.assertRaisesMessage(CommandError, message):
            call_command(
                "run_mcp_evals",
                url="http://localhost:8787/mcp",
                scenarios=Path("gone.yaml"),
                out=Path("gone.json"),
                **options,
            )


class TestRunCommandTools(SimpleTestCase):
    @parameterized.expand(
        [
            ("a_tool_the_server_does_not_list", ["nope"], "tools the server does not list: nope"),
            ("an_empty_name", [""], "--tool must name a tool"),
        ]
    )
    @override_settings(**GATEWAY)
    def test_a_bad_tool_fails_the_command_with_its_own_message(
        self, _name: str, tools: list[str], message: str
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            scenarios = Path(directory) / "scenarios.yaml"
            scenarios.write_text(
                "version: 1\nscenarios:\n"
                "  - {id: a-scenario, intent: List the flags., success_criteria: Returns the flags.}\n"
            )

            with patch.object(runner, "_mcp_session", _task_group_session(("exec-read",))):
                with self.assertRaises(CommandError) as raised:
                    call_command(
                        "run_mcp_evals",
                        url="http://localhost:8787/mcp",
                        scenarios=scenarios,
                        out=Path(directory) / "run.json",
                        tool=tools,
                    )

        assert str(raised.exception) == message
