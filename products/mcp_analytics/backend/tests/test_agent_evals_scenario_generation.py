import json
import stat
import asyncio
import tempfile
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

import httpx
import anthropic
from anthropic.types import Message, StopReason, TextBlock, Usage
from parameterized import parameterized

from posthog.hogql.parser import parse_select

from products.mcp_analytics.backend.agent_evals.scenario_generation import (
    FETCH_QUERY,
    CallSample,
    DraftCutShort,
    Drafter,
    QueryFailed,
    RecordedCall,
    TaskDraft,
    draft_scenario,
    fetch_calls,
    generate_scenarios,
    make_drafter,
    scenario_id,
    scenarios_yaml,
)
from products.mcp_analytics.backend.agent_evals.scenarios import Scenario, load_scenarios
from products.mcp_analytics.backend.management.commands import generate_mcp_eval_scenarios

API_KEY = "phx_example_key_do_not_echo"
SAMPLE = CallSample(
    tool="example-widget-list", outcome="failed", days=7, limit=5, property_filters={"$mcp_project_id": "123"}
)
CALL = RecordedCall(
    tool="example-widget-list",
    intent="Check the widgets again",
    parameters='{"widget_ids": ["w-1", "w-2"], "limit": 5}',
    error_code="validation_error",
)
DRAFT = TaskDraft(
    usable=True,
    intent="List the widgets w-1 and w-2, at most 5 results.",
    success_criteria="The answer names widgets w-1 and w-2.",
)


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(
        base_url="https://example.com",
        headers={"Authorization": f"Bearer {API_KEY}"},
        transport=httpx.MockTransport(handler),
    )


def _fetch(sample: CallSample, rows: list[list[object]]) -> tuple[list[httpx.Request], tuple[RecordedCall, ...]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"results": rows})

    return seen, fetch_calls(_client(handler), 42, sample)


class TestFetchCalls(SimpleTestCase):
    def test_the_query_is_valid_hogql(self) -> None:
        parse_select(FETCH_QUERY)

    @parameterized.expand(
        [
            ("quote_in_tool", "tool'; DROP TABLE events --", "123"),
            ("quote_in_property_value", "example-widget-list", "1' OR '1'='1"),
            ("placeholder_syntax", "{filters}", "{tool}"),
        ]
    )
    def test_caller_values_stay_out_of_the_query_text(self, _name: str, tool: str, property_value: str) -> None:
        sample = CallSample(
            tool=tool, outcome="succeeded", days=3, limit=9, property_filters={"$mcp_project_id": property_value}
        )

        [request], _ = _fetch(sample, [])

        body = json.loads(request.content)["query"]
        assert body["query"] == FETCH_QUERY
        assert "{filters}" in body["query"]
        assert body["values"] == {"tool": tool, "failed": False, "limit": 9}
        assert body["filters"] == {
            "dateRange": {"date_from": "-3d"},
            "properties": [{"type": "event", "key": "$mcp_project_id", "operator": "exact", "value": property_value}],
        }

    def test_the_request_goes_to_the_project_query_endpoint_with_the_bearer_key(self) -> None:
        [request], _ = _fetch(SAMPLE, [])

        assert (request.method, request.url.path) == ("POST", "/api/projects/42/query/")
        assert request.headers["Authorization"] == f"Bearer {API_KEY}"

    def test_rows_become_recorded_calls_and_an_empty_error_code_becomes_none(self) -> None:
        _, calls = _fetch(
            SAMPLE, [["tool-a", "intent a", '{"a": 1}', "rate_limited"], ["tool-a", "intent b", "{}", None]]
        )

        assert calls == (
            RecordedCall(tool="tool-a", intent="intent a", parameters='{"a": 1}', error_code="rate_limited"),
            RecordedCall(tool="tool-a", intent="intent b", parameters="{}", error_code=None),
        )

    @parameterized.expand(
        [
            ("rejected", httpx.Response(401, json={"detail": "Invalid token."}), "HTTP 401: Invalid token."),
            ("not_json", httpx.Response(502, text="<html>bad gateway</html>"), "HTTP 502"),
            ("not_a_query_result", httpx.Response(200, json={"unexpected": True}), "not a query result"),
            ("unreachable", httpx.ConnectError("connection refused"), "ConnectError"),
            ("a_detail_that_echoes_the_key", httpx.Response(401, json={"detail": f"Bad token {API_KEY}"}), "HTTP 401: Bad token [redacted]"),
            ("a_detail_that_is_not_text", httpx.Response(400, json={"detail": {"token": API_KEY}}), "HTTP 400"),
            ("a_long_detail_with_control_characters", httpx.Response(400, json={"detail": "\x1b[31m" + "x" * 5000}), "HTTP 400: [31mxxx"),
            ("rows_that_are_objects", httpx.Response(200, json={"results": [{"a": 1, "b": 2, "c": 3, "d": 4}]}), "not a query result"),
            ("rows_that_are_text", httpx.Response(200, json={"results": ["abcd"]}), "not a query result"),
            ("cells_that_are_not_text", httpx.Response(200, json={"results": [[1, 2, 3, 4]]}), "not a query result"),
            ("a_missing_intent", httpx.Response(200, json={"results": [["t", None, "{}", None]]}), "not a query result"),
        ]
    )  # fmt: skip
    def test_a_failed_request_is_a_clear_error_without_the_key(
        self, _name: str, outcome: httpx.Response | Exception, message: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with self.assertRaises(QueryFailed) as raised:
            fetch_calls(_client(handler), 42, SAMPLE)

        assert message in str(raised.exception)
        assert API_KEY not in str(raised.exception)
        assert len(str(raised.exception)) < 300 and str(raised.exception).isprintable()


class _FakeMessages:
    def __init__(self, response: Message) -> None:
        self.response = response
        self.sent: dict[str, Any] = {}

    async def create(self, **kwargs: object) -> Message:
        self.sent = kwargs
        return self.response


def _reply(text: str, stop_reason: StopReason = "end_turn") -> Message:
    return Message.model_construct(
        id="m", type="message", role="assistant", model="claude-sonnet-5-5", content=[TextBlock(type="text", text=text)],
        stop_reason=stop_reason, stop_sequence=None, usage=Usage(input_tokens=1, output_tokens=1),
    )  # fmt: skip


def _drafter(messages: _FakeMessages) -> Drafter:
    return make_drafter(cast(anthropic.AsyncAnthropic, SimpleNamespace(messages=messages)), "claude-sonnet-5-5")


def _fixed(draft: TaskDraft) -> Drafter:
    async def drafter(call: RecordedCall) -> TaskDraft:
        return draft

    return drafter


async def _crashing(call: RecordedCall) -> TaskDraft:
    raise TimeoutError("read timed out")


_REPLY_JSON = json.dumps({"usable": True, "intent": DRAFT.intent, "success_criteria": DRAFT.success_criteria})


class TestMakeDrafter(SimpleTestCase):
    def test_the_recorded_call_is_user_data_and_the_reply_is_structured(self) -> None:
        fake = _FakeMessages(_reply(_REPLY_JSON))

        draft = asyncio.run(_drafter(fake)(CALL))

        assert draft == DRAFT
        user_message = fake.sent["messages"][0]["content"]
        assert json.loads(user_message) == {
            "tool": "example-widget-list",
            "note": "Check the widgets again",
            "arguments": '{"widget_ids": ["w-1", "w-2"], "limit": 5}',
        }
        assert "Check the widgets again" not in fake.sent["system"]
        assert fake.sent["output_config"]["format"]["schema"]["required"] == ["usable", "intent", "success_criteria"]

    @parameterized.expand([("refusal",), ("max_tokens",)])
    def test_a_reply_that_did_not_end_normally_is_an_error_not_a_draft(self, stop_reason: StopReason) -> None:
        with self.assertRaisesMessage(DraftCutShort, stop_reason):
            asyncio.run(_drafter(_FakeMessages(_reply(_REPLY_JSON, stop_reason)))(CALL))


class TestDraftScenario(SimpleTestCase):
    @parameterized.expand(
        [
            ("usable", _fixed(DRAFT), Scenario(id="example-widget-list-validation-error-7", intent=DRAFT.intent, success_criteria=DRAFT.success_criteria, expected_tools=("example-widget-list",), source="recorded")),
            ("unusable", _fixed(TaskDraft(usable=False, intent="", success_criteria="")), "unusable"),
            ("fails_scenario_validation", _fixed(TaskDraft(usable=True, intent="Too short", success_criteria="ok")), "invalid"),
            ("model_call_raised", _crashing, "model_error TimeoutError"),
            ("tag_characters_a_reviewer_cannot_see", _fixed(TaskDraft(usable=True, intent=DRAFT.intent + "\U000e0064\U000e006f end", success_criteria=DRAFT.success_criteria)), "invalid"),
            ("a_direction_override_a_reviewer_cannot_see", _fixed(TaskDraft(usable=True, intent=DRAFT.intent, success_criteria="\u202e" + DRAFT.success_criteria)), "invalid"),
            ("a_variation_selector_a_reviewer_cannot_see", _fixed(TaskDraft(usable=True, intent=DRAFT.intent + "\ufe01\U000e0101", success_criteria=DRAFT.success_criteria)), "invalid"),
            ("a_blank_hangul_filler_a_reviewer_cannot_see", _fixed(TaskDraft(usable=True, intent=DRAFT.intent, success_criteria=DRAFT.success_criteria + "\u3164")), "invalid"),
            ("default_ignorable_marks_a_reviewer_cannot_see", _fixed(TaskDraft(usable=True, intent=DRAFT.intent + "\u180b\u034f\u17b4", success_criteria=DRAFT.success_criteria)), "invalid"),
            ("a_reply_with_a_wrong_type_is_not_trusted", _drafter(_FakeMessages(_reply(json.dumps({"usable": "false", "intent": DRAFT.intent, "success_criteria": DRAFT.success_criteria})))), "invalid"),
            ("surrounding_whitespace_is_trimmed", _fixed(TaskDraft(usable=True, intent=DRAFT.intent + " \x85", success_criteria="\n" + DRAFT.success_criteria)), Scenario(id="example-widget-list-validation-error-7", intent=DRAFT.intent, success_criteria=DRAFT.success_criteria, expected_tools=("example-widget-list",), source="recorded")),
        ]
    )  # fmt: skip
    def test_outcome(self, _name: str, drafter: Drafter, expected: Scenario | str) -> None:
        assert asyncio.run(draft_scenario(CALL, 7, drafter)) == expected


class TestGenerateScenarios(SimpleTestCase):
    def test_one_bad_call_is_counted_and_the_rest_survive(self) -> None:
        calls = tuple(RecordedCall(tool="t", intent=f"note {n}", parameters="{}", error_code=None) for n in range(1, 6))
        drafts = {
            "note 1": DRAFT,
            "note 2": TaskDraft(usable=False, intent="", success_criteria=""),
            "note 3": TaskDraft(usable=True, intent="Too short", success_criteria="ok"),
            "note 4": None,
            "note 5": DRAFT,
        }

        async def drafter(call: RecordedCall) -> TaskDraft:
            draft = drafts[call.intent]
            if draft is None:
                raise TimeoutError("read timed out")
            return draft

        result = asyncio.run(generate_scenarios(calls, drafter, concurrency=2))

        assert [scenario.id for scenario in result.scenarios] == ["t-ok-1", "t-ok-5"]
        assert result.skipped == {"unusable": 1, "invalid": 1, "model_error TimeoutError": 1}

    @parameterized.expand(
        [
            ("plain", "example-widget-list", "validation_error"),
            ("punctuation_and_case", "Example.Tool/List v2", "HTTP 429: Too Many!"),
            ("only_symbols", "!!!", "???"),
            ("very_long", "tool-" * 30, "code-" * 30),
        ]
    )
    def test_ids_are_valid_bounded_and_unique_per_call(self, _name: str, tool: str, error_code: str) -> None:
        ids = [scenario_id(tool, error_code, number) for number in (1, 2, 12)]

        for identifier in ids:
            Scenario(id=identifier, intent="x" * 10, success_criteria="y" * 10)
        assert len(set(ids)) == 3


class TestScenariosYaml(SimpleTestCase):
    def test_the_file_loads_back_unchanged(self) -> None:
        scenarios = (
            Scenario(
                id="a-ok-1",
                intent="Find the widget named 'Quarterly: totals' and say why it is # hidden.\nUse the example project.",
                success_criteria='  Names the widget.  It is "hidden" for a reason: yes.',
                expected_tools=("example-widget-get", "other"),
            ),
            Scenario(
                id="a-ok-2", intent="Plain request here.", success_criteria="Plain answer here.", source="recorded"
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scenarios.yaml"
            path.write_text(scenarios_yaml(scenarios).replace("reviewed: false", "reviewed: true"))

            assert load_scenarios(path).scenarios == scenarios

    @parameterized.expand([("says_nobody_reviewed_it", "reviewed: false\n"), ("does_not_say", "")])
    def test_a_file_with_a_recorded_scenario_is_refused_when_it(self, _name: str, review_line: str) -> None:
        recorded = Scenario(
            id="a-ok-1", intent="Plain request here.", success_criteria="Plain answer here.", source="recorded"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scenarios.yaml"
            path.write_text(scenarios_yaml((recorded,)).replace("reviewed: false\n", review_line))

            with self.assertRaisesMessage(ValueError, "set `reviewed: true`"):
                load_scenarios(path)


GATEWAY = {"AI_GATEWAY_URL": "https://gateway.example.com/v1", "AI_GATEWAY_API_KEY": "phs_invented"}


class TestGenerateCommand(SimpleTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def _run(self, **options: object) -> str:
        defaults: dict[str, object] = {"project_id": 42, "tool": "t", "out": self.directory / "out.yaml"}
        stdout = StringIO()
        call_command("generate_mcp_eval_scenarios", stdout=stdout, **{**defaults, **options})
        return stdout.getvalue()

    @parameterized.expand(
        [
            ("missing_posthog_key", {"POSTHOG_PERSONAL_API_KEY": ""}, {}, "POSTHOG_PERSONAL_API_KEY"),
            ("property_without_equals", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"property": ["nokey"]}, "--property"),
            ("property_given_twice", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"property": ["a=1", "a=2"]}, "--property a is given more than once"),
            ("bad_host", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"host": "ftp://example.com"}, "--host"),
            ("malformed_host", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"host": "https://user:hunter2@[::1"}, "--host"),
            ("cleartext_host", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"host": "http://example.com"}, "--host must be https"),
            ("non_positive_limit", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"limit": 0}, "--limit"),
            ("out_is_a_directory", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"out": Path(tempfile.gettempdir())}, "--out"),
            ("out_in_the_public_repository", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"out": Path(settings.BASE_DIR) / "scenarios.yaml"}, "--out is inside this repository"),
        ]
    )  # fmt: skip
    @override_settings(**GATEWAY)
    def test_bad_input_fails_before_any_request(
        self, _name: str, env: dict[str, str], options: dict[str, object], message: str
    ) -> None:
        with mock.patch.dict("os.environ", env), self.assertRaises(CommandError) as raised:
            self._run(**options)

        assert message in str(raised.exception)
        assert API_KEY not in str(raised.exception)
        assert "hunter2" not in str(raised.exception)

    @parameterized.expand(
        [
            ("that_is_not_configured", "", "", {}, "AI_GATEWAY_URL and AI_GATEWAY_API_KEY must be configured"),
            ("in_clear_on_another_machine", "http://gateway.example.com/v1", "phs_invented", {}, "AI_GATEWAY_URL must be https"),
            ("whose_credential_records_prompts", "https://gateway.example.com/v1", "phe_invented", {}, "--allow-recorded-prompts"),
            ("whose_recording_is_accepted_then_the_next_check", "https://gateway.example.com/v1", "phe_invented", {"allow_recorded_prompts": True, "limit": 0}, "--limit must be a positive integer"),
        ]
    )  # fmt: skip
    def test_the_command_fails_before_any_request_for_a_gateway(
        self, _name: str, url: str, key: str, options: dict[str, object], message: str
    ) -> None:
        with (
            override_settings(AI_GATEWAY_URL=url, AI_GATEWAY_API_KEY=key),
            mock.patch.dict("os.environ", {"POSTHOG_PERSONAL_API_KEY": API_KEY}),
            self.assertRaisesMessage(CommandError, message),
        ):
            self._run(host="https://unreachable.invalid", **options)

    @parameterized.expand(
        [
            ("a_symlink_in_the_repository_to_a_private_path", "--out is inside this repository"),
            ("a_writable_file_in_a_read_only_directory", "permission denied"),
            ("a_directory_that_cannot_be_searched", "permission denied"),
        ]
    )
    @override_settings(**GATEWAY)
    def test_out_is_judged_by_the_entry_written_not_what_it_points_to(self, name: str, message: str) -> None:
        directory = self.directory / "directory"
        directory.mkdir()
        out = directory / "out.yaml"
        base_dir = settings.BASE_DIR
        if name == "a_symlink_in_the_repository_to_a_private_path":
            out.symlink_to(self.directory / "private.yaml")
            base_dir = str(directory)
        else:
            out.touch()
            directory.chmod(0o500 if name == "a_writable_file_in_a_read_only_directory" else 0o200)
            self.addCleanup(directory.chmod, 0o700)

        with (
            override_settings(BASE_DIR=base_dir),
            mock.patch.dict("os.environ", {"POSTHOG_PERSONAL_API_KEY": API_KEY}),
            self.assertRaisesMessage(CommandError, message),
        ):
            self._run(out=out)

    def _run_with(self, drafter: Drafter, **options: object) -> str:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"results": [["t", "Check it again", "{}", None]]})

        def make_drafter(model_client: anthropic.AsyncAnthropic, model: str) -> Drafter:
            self.drafting_client = model_client
            return drafter

        client = _client(handler)

        def query_client(**options: object) -> httpx.Client:
            self.query_client_options = options
            return client

        with (
            mock.patch.dict("os.environ", {"POSTHOG_PERSONAL_API_KEY": API_KEY}),
            mock.patch.object(generate_mcp_eval_scenarios.httpx, "Client", query_client),
            mock.patch.object(generate_mcp_eval_scenarios, "make_drafter", make_drafter),
        ):
            return self._run(**options)

    @override_settings(**GATEWAY)
    def test_drafting_asks_the_gateway_to_keep_the_recorded_calls_off_its_record(self) -> None:
        self._run_with(_fixed(DRAFT), host="http://localhost:8010")

        assert self.drafting_client.default_headers["X-PostHog-Privacy-Mode"] == "true"

    @override_settings(**GATEWAY)
    def test_the_posthog_key_never_goes_to_a_proxy_named_by_the_environment(self) -> None:
        self._run_with(_fixed(DRAFT), host="http://localhost:8010")

        assert self.query_client_options["trust_env"] is False

    @override_settings(**GATEWAY)
    def test_a_run_writes_private_scenarios_the_runner_loads_once_reviewed(self) -> None:
        out = self.directory / "out.yaml"

        printed = self._run_with(_fixed(DRAFT), host="http://localhost:8010")

        assert stat.S_IMODE(out.stat().st_mode) == 0o600
        with self.assertRaisesMessage(ValueError, "set `reviewed: true`"):
            load_scenarios(out)
        out.write_text(out.read_text().replace("reviewed: false", "reviewed: true"))
        [scenario] = load_scenarios(out).scenarios
        assert (scenario.id, scenario.intent, scenario.expected_tools) == ("t-ok-1", DRAFT.intent, ("t",))
        assert printed.splitlines() == [f"wrote 1 scenarios to {out}", "skipped 0 calls"]

    @override_settings(**GATEWAY)
    def test_a_rerun_replaces_the_file_so_an_earlier_reader_never_sees_the_new_drafts(self) -> None:
        out = self.directory / "out.yaml"
        out.write_text("from an earlier run")
        out.chmod(0o644)

        with out.open() as held_open:
            self._run_with(_fixed(DRAFT))

            assert held_open.read() == "from an earlier run"
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
        assert DRAFT.intent in out.read_text()

    @override_settings(**GATEWAY)
    def test_a_symlink_put_at_the_path_while_drafting_is_replaced_not_followed(self) -> None:
        out, elsewhere = self.directory / "out.yaml", self.directory / "elsewhere.yaml"

        async def swapping(call: RecordedCall) -> TaskDraft:
            out.symlink_to(elsewhere)
            return DRAFT

        self._run_with(swapping)

        assert not out.is_symlink()
        assert DRAFT.intent in out.read_text()
        assert not elsewhere.exists()

    @override_settings(**GATEWAY)
    def test_a_run_that_keeps_nothing_writes_nothing_and_says_why(self) -> None:
        with self.assertRaises(CommandError) as raised:
            self._run_with(_fixed(TaskDraft(usable=False, intent="", success_criteria="")))

        assert str(raised.exception) == "no scenarios kept: skipped 1 calls (unusable 1)"
        assert not (self.directory / "out.yaml").exists()

    @parameterized.expand(
        [
            ("a_rejected_key", anthropic.AuthenticationError, 401),
            ("a_key_without_access", anthropic.PermissionDeniedError, 403),
            ("an_unknown_model", anthropic.NotFoundError, 404),
        ]
    )
    @override_settings(**GATEWAY)
    def test_a_request_the_provider_rejects_stops_the_run_with_the_reason(
        self, _name: str, error: type[anthropic.APIStatusError], status: int
    ) -> None:
        async def rejected(call: RecordedCall) -> TaskDraft:
            response = httpx.Response(status, request=httpx.Request("POST", "https://example.com"))
            raise error("rejected", response=response, body=None)

        with self.assertRaises(CommandError) as raised:
            self._run_with(rejected)

        assert f"HTTP {status}" in str(raised.exception)
        assert not (self.directory / "out.yaml").exists()
