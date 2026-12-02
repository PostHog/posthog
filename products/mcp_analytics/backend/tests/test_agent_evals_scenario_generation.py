import json
import asyncio
import tempfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from unittest import mock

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

API_KEY = "phx_example_key_do_not_echo"
SAMPLE = CallSample(
    tool="example-widget-list", outcome="failed", days=7, limit=5, properties={"$mcp_project_id": "123"}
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
            tool=tool, outcome="succeeded", days=3, limit=9, properties={"$mcp_project_id": property_value}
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

    def test_rows_become_recorded_calls_and_a_null_error_code_becomes_empty(self) -> None:
        _, calls = _fetch(
            SAMPLE, [["tool-a", "intent a", '{"a": 1}', "rate_limited"], ["tool-a", "intent b", "{}", None]]
        )

        assert calls == (
            RecordedCall(tool="tool-a", intent="intent a", parameters='{"a": 1}', error_code="rate_limited"),
            RecordedCall(tool="tool-a", intent="intent b", parameters="{}", error_code=""),
        )

    @parameterized.expand(
        [
            ("rejected", httpx.Response(401, json={"detail": "Invalid token."}), "HTTP 401: Invalid token."),
            ("not_json", httpx.Response(502, text="<html>bad gateway</html>"), "HTTP 502"),
            ("not_a_query_result", httpx.Response(200, json={"unexpected": True}), "not a query result"),
            ("unreachable", httpx.ConnectError("connection refused"), "ConnectError"),
        ]
    )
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
        with self.assertRaisesMessage(ValueError, f"drafter stopped with {stop_reason}"):
            asyncio.run(_drafter(_FakeMessages(_reply(_REPLY_JSON, stop_reason)))(CALL))


class TestDraftScenario(SimpleTestCase):
    @parameterized.expand(
        [
            ("usable", _fixed(DRAFT), Scenario(id="example-widget-list-validation-error-7", intent=DRAFT.intent, success_criteria=DRAFT.success_criteria, expected_tools=("example-widget-list",))),
            ("unusable", _fixed(TaskDraft(usable=False, intent="", success_criteria="")), "unusable"),
            ("fails_scenario_validation", _fixed(TaskDraft(usable=True, intent="Too short", success_criteria="ok")), "invalid"),
            ("model_call_raised", _crashing, "model_error"),
        ]
    )  # fmt: skip
    def test_outcome(self, _name: str, drafter: Drafter, expected: Scenario | str) -> None:
        assert asyncio.run(draft_scenario(CALL, 7, drafter)) == expected


class TestGenerateScenarios(SimpleTestCase):
    def test_one_bad_call_is_counted_and_the_rest_survive(self) -> None:
        calls = tuple(RecordedCall(tool="t", intent=f"note {n}", parameters="{}", error_code="") for n in range(1, 6))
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
        assert result.skipped == {"unusable": 1, "invalid": 1, "model_error": 1}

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
            Scenario(id="a-ok-2", intent="Plain request here.", success_criteria="Plain answer here."),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scenarios.yaml"
            path.write_text(scenarios_yaml(scenarios))

            assert load_scenarios(path).scenarios == scenarios


class TestGenerateCommand(SimpleTestCase):
    def _run(self, **options: object) -> None:
        defaults: dict[str, object] = {"project_id": 42, "tool": "t", "out": Path("/nonexistent/out.yaml")}
        call_command("generate_mcp_eval_scenarios", **{**defaults, **options})

    @parameterized.expand(
        [
            ("missing_posthog_key", {"POSTHOG_PERSONAL_API_KEY": ""}, {}, "POSTHOG_PERSONAL_API_KEY"),
            ("property_without_equals", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"property": ["nokey"]}, "--property"),
            ("bad_host", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"host": "ftp://example.com"}, "--host"),
            ("non_positive_limit", {"POSTHOG_PERSONAL_API_KEY": API_KEY}, {"limit": 0}, "--limit"),
        ]
    )
    @override_settings(ANTHROPIC_API_KEY="sk-example")
    def test_bad_input_fails_before_any_request(
        self, _name: str, env: dict[str, str], options: dict[str, object], message: str
    ) -> None:
        with mock.patch.dict("os.environ", env), self.assertRaises(CommandError) as raised:
            self._run(**options)

        assert message in str(raised.exception)
        assert API_KEY not in str(raised.exception)
