import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import requests
import responses
from parameterized import parameterized

from posthog.egress.dataforseo.transport import DATAFORSEO_API_URL, DataForSEOEgressBudgetExhausted

from products.aeo.backend.dataforseo import LiveResult, post_live
from products.aeo.backend.engines import _ThreadSessions

PATH = "/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced"
URL = f"{DATAFORSEO_API_URL}{PATH}"
RESULT = {"markdown": "An answer.", "sources": []}


def envelope(
    status_code: int = 20000,
    status_message: str = "Ok.",
    *,
    result: list[dict[str, Any]] | None = None,
    cost: float = 0.004,
    top_status_code: int = 20000,
) -> dict[str, Any]:
    """DataForSEO's response shape: a 200 whose envelope and task each carry their own status."""
    return {
        "version": "0.1.20261204",
        "status_code": top_status_code,
        "status_message": "Ok." if top_status_code == 20000 else "Authentication failed.",
        "cost": cost,
        "tasks_count": 1,
        "tasks_error": 0 if status_code == 20000 else 1,
        "tasks": [
            {
                "id": "12051200-0000-0000-0000-000000000000",
                "status_code": status_code,
                "status_message": status_message,
                "cost": cost,
                "result_count": len(result or []),
                "data": {},
                "result": result,
            }
        ],
    }


@pytest.fixture(autouse=True)
def dataforseo_account() -> Iterator[None]:
    # A budget no test can spend, so the shared limiter neither sheds nor paces these calls.
    with (
        override_settings(
            DATAFORSEO_LOGIN="login",
            DATAFORSEO_PASSWORD="password",
            DATAFORSEO_EGRESS_PER_MINUTE_BUDGET=1_000_000,
            DATAFORSEO_EGRESS_HOURLY_BUDGET=1_000_000,
        ),
        patch("products.aeo.backend.dataforseo.DATAFORSEO_BACKOFF", MagicMock()),
    ):
        yield


@parameterized.expand(
    [
        ("answered", [{"json": envelope(result=[RESULT])}], LiveResult(result=RESULT, cost_usd=0.004), 1),
        (
            "task_error_keeps_its_cost",
            [{"json": envelope(40210, "Insufficient funds.", cost=0)}],
            LiveResult(cost_usd=0.0, error="dataforseo_40210: Insufficient funds."),
            1,
        ),
        (
            "envelope_error",
            [{"json": envelope(top_status_code=40100, cost=0)}],
            LiveResult(cost_usd=0.0, error="dataforseo_40100: Authentication failed."),
            1,
        ),
        (
            "too_many_simultaneous_requests_retries",
            [{"json": envelope(40209, "Too many simultaneous queries.", cost=0)}, {"json": envelope(result=[RESULT])}],
            LiveResult(result=RESULT, cost_usd=0.004),
            2,
        ),
        (
            "rate_limit_until_the_attempts_run_out",
            [{"json": envelope(40202, "The rate-limit per minute has been exceeded.", cost=0)}] * 3,
            LiveResult(cost_usd=0.0, error="dataforseo_40202: The rate-limit per minute has been exceeded."),
            3,
        ),
        (
            "search_engine_error_retries",
            [{"json": envelope(40101, "Internal SE Server Error.", cost=0)}, {"json": envelope(result=[RESULT])}],
            LiveResult(result=RESULT, cost_usd=0.004),
            2,
        ),
        (
            "http_throttle_retries",
            [{"status": 429, "body": "busy"}, {"json": envelope(result=[RESULT])}],
            LiveResult(result=RESULT, cost_usd=0.004),
            2,
        ),
        # A 504 can follow a live task that ran and was billed, so it is not sent again.
        ("gateway_timeout_is_not_retried", [{"status": 504, "body": "timeout"}], LiveResult(error="http_504"), 1),
        ("server_error_is_not_retried", [{"status": 500, "body": "error"}], LiveResult(error="http_500"), 1),
        ("unavailable_is_not_retried", [{"status": 503, "body": "busy"}], LiveResult(error="http_503"), 1),
        ("not_json", [{"body": "<html>"}], LiveResult(error="invalid_response: the body is not JSON"), 1),
        ("timeout_is_not_retried", [{"body": requests.ReadTimeout("read timed out")}], None, 1),
    ]
)
def test_post_live_reads_dataforseo_statuses(
    _name: str, answers: list[dict[str, Any]], expected: LiveResult | None, calls: int
) -> None:
    with (
        responses.RequestsMock() as dataforseo,
        patch("products.aeo.backend.dataforseo.DATAFORSEO_BACKOFF") as backoff,
    ):
        for answer in answers:
            dataforseo.add(responses.POST, URL, **answer)

        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

        assert len(dataforseo.calls) == calls
    # Every worker waits out each throttled answer, longer on each attempt, before the next one goes out.
    assert [call.args[0] for call in backoff.pause.call_args_list] == [10 * 2**attempt for attempt in range(calls - 1)]
    if expected is None:
        assert live.result is None and live.error is not None and live.error.startswith("ReadTimeout")
    else:
        assert live == expected


def test_post_live_retries_a_call_the_egress_budget_shed_then_gives_up() -> None:
    with (
        patch(
            "products.aeo.backend.dataforseo.dataforseo_request",
            side_effect=DataForSEOEgressBudgetExhausted("spent"),
        ) as request,
        patch("products.aeo.backend.dataforseo.DATAFORSEO_BACKOFF") as backoff,
        patch("products.aeo.backend.dataforseo.time.sleep") as sleep,
    ):
        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

    assert request.call_count == 3
    # PostHog's own budget shed the call, so only this worker waits, and no other worker is held back.
    assert [call.args[0] for call in sleep.call_args_list] == [10, 20]
    backoff.pause.assert_not_called()
    assert live == LiveResult(error="egress_budget_exhausted: PostHog's DataForSEO budget is spent")


def test_post_live_gives_up_at_once_when_the_shared_budget_frees_too_late() -> None:
    with (
        responses.RequestsMock() as dataforseo,
        patch("products.aeo.backend.dataforseo.pace_seconds_dataforseo", return_value=3600.0),
        patch("products.aeo.backend.dataforseo.time.sleep") as sleep,
    ):
        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

        assert len(dataforseo.calls) == 0
    sleep.assert_not_called()
    assert live == LiveResult(error="egress_budget_exhausted: PostHog's DataForSEO budget is spent")


def test_post_live_sends_nothing_once_the_engine_is_turned_off_during_a_wait() -> None:
    turned_off = iter([False, True])
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(responses.POST, URL, json=envelope(40209, "Too many simultaneous queries.", cost=0))

        live = post_live(
            PATH,
            {"keyword": "q"},
            _ThreadSessions(trust_env=False),
            team_id=str(uuid.uuid4()),
            turned_off=lambda: next(turned_off),
        )

        assert len(dataforseo.calls) == 1
    assert live == LiveResult(error="engine_turned_off: the engine was turned off during the run")


def test_post_live_reads_a_status_that_is_not_a_number_as_a_failed_call() -> None:
    body = envelope(result=[RESULT])
    body["tasks"][0]["status_code"] = [40209]
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(responses.POST, URL, json=body)

        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

    assert live.result is None and live.error is not None and live.error.startswith("dataforseo_None")


@override_settings(DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET=1)
def test_a_project_past_its_daily_dataforseo_budget_makes_no_call() -> None:
    team_id, other_team_id = str(uuid.uuid4()), str(uuid.uuid4())
    sessions = _ThreadSessions(trust_env=False)
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(responses.POST, URL, json=envelope(result=[RESULT]))

        first = post_live(PATH, {"keyword": "q"}, sessions, team_id=team_id)
        second = post_live(PATH, {"keyword": "q"}, sessions, team_id=team_id)
        other = post_live(PATH, {"keyword": "q"}, sessions, team_id=other_team_id)

        assert len(dataforseo.calls) == 2
    assert first.error is None and other.error is None
    assert second == LiveResult(error="team_budget_exhausted: the project's daily DataForSEO budget is spent")


@parameterized.expand([("one_call_a_day", 1, 1), ("no_calls_a_day", 0, 0)])
def test_every_request_that_goes_out_costs_the_project_one_call(_name: str, daily_calls: int, sent: int) -> None:
    with (
        override_settings(DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET=daily_calls),
        responses.RequestsMock(assert_all_requests_are_fired=False) as dataforseo,
    ):
        dataforseo.add(responses.POST, URL, json=envelope(40209, "Too many simultaneous queries.", cost=0))
        dataforseo.add(responses.POST, URL, json=envelope(result=[RESULT]))

        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

        assert len(dataforseo.calls) == sent
    assert live == LiveResult(error="team_budget_exhausted: the project's daily DataForSEO budget is spent")
