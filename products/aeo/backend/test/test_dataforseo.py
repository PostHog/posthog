from collections.abc import Iterator
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import requests
import responses
from parameterized import parameterized

from posthog.egress.dataforseo.transport import DATAFORSEO_API_URL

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
            "http_server_error_retries",
            [{"status": 503, "body": "busy"}, {"json": envelope(result=[RESULT])}],
            LiveResult(result=RESULT, cost_usd=0.004),
            2,
        ),
        ("not_json", [{"body": "<html>"}], LiveResult(error="invalid_response: the body is not JSON"), 1),
        ("timeout_is_not_retried", [{"body": requests.ReadTimeout("read timed out")}], None, 1),
    ]
)
def test_post_live_reads_dataforseo_statuses(
    _name: str, answers: list[dict[str, Any]], expected: LiveResult | None, calls: int
) -> None:
    with responses.RequestsMock() as dataforseo:
        for answer in answers:
            dataforseo.add(responses.POST, URL, **answer)

        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False))

        assert len(dataforseo.calls) == calls
    if expected is None:
        assert live.result is None and live.error is not None and live.error.startswith("ReadTimeout")
    else:
        assert live == expected
