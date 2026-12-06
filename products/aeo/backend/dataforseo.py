"""The DataForSEO client for AI visibility engines, on PostHog's own account.

`post_live` sends one live task for a project and reads DataForSEO's answer, within the account's shared egress
budget and the project's own daily budget. The engines use DataForSEO's live endpoints. A run checks each prompt on a
worker thread and records it when every engine has answered, and a standard-queue task can take up to 45 minutes, so
polling the queue would hold a worker that long per prompt. Live costs more per answer and answers within about two
minutes, like the gateway engines.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from django.conf import settings

import requests
import structlog

from posthog.dataclasses import frozen
from posthog.egress.dataforseo.limiter import pace_seconds_dataforseo
from posthog.egress.dataforseo.transport import (
    DataForSEOEgressBudgetExhausted,
    DataForSEOJSON,
    DataForSEOProjectBudgetExhausted,
    dataforseo_request,
)
from posthog.egress.limiter.policies import Priority

from products.aeo.backend.engines import _request_error, _SharedBackoff, _ThreadSessions

logger = structlog.get_logger(__name__)

EGRESS_SOURCE = "aeo"
LIVE_TIMEOUT_SECONDS: tuple[float, float] = (10.0, 150.0)

STATUS_OK = 20000
# 40101 is the search engine failing the request, which a retry usually gets past. DataForSEO bills no failed task.
RETRYABLE_STATUS_CODES = frozenset({40101, 40202, 40209, 50000, 50301, 50401})
# Only a 429 says the task was not accepted. Any 5xx can come after a live task that ran and was billed, like a
# timeout, so none is sent again.
RETRYABLE_HTTP_STATUS_CODES = frozenset({429})
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 10
MAX_PACE_SECONDS = 60.0
MAX_ERROR_MESSAGE_LENGTH = 200

DATAFORSEO_BACKOFF = _SharedBackoff()


@frozen
class LiveResult:
    """One live call: its first result, or the reason there is none. `cost_usd` is what DataForSEO billed."""

    result: dict[str, Any] | None = None
    cost_usd: float | None = None
    error: str | None = None


@frozen
class _CallStatus:
    code: int | None
    message: str
    task: dict[str, Any]


def _status(body: dict[str, Any]) -> _CallStatus:
    """The status that decides the call: the envelope's when it failed as a whole, else the task's. A status that is
    not a number reads as None, which no retry or success rule matches."""
    tasks = body.get("tasks")
    task = tasks[0] if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict) else {}
    source = body if body.get("status_code") != STATUS_OK else task
    code = source.get("status_code")
    return _CallStatus(
        code=code if isinstance(code, int) and not isinstance(code, bool) else None,
        message=str(source.get("status_message") or ""),
        task=task,
    )


def _cost(body: dict[str, Any], task: dict[str, Any]) -> float | None:
    for value in (task.get("cost"), body.get("cost")):
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
    return None


def _pause_before_retry(attempt: int) -> None:
    DATAFORSEO_BACKOFF.pause(RETRY_BASE_SECONDS * 2**attempt)


EGRESS_BUDGET_SPENT = "egress_budget_exhausted: PostHog's DataForSEO budget is spent"
TEAM_BUDGET_SPENT = "team_budget_exhausted: the project's daily DataForSEO budget is spent"
TURNED_OFF = "engine_turned_off: the engine was turned off during the run"


def post_live(
    path: str,
    task: dict[str, DataForSEOJSON],
    sessions: _ThreadSessions,
    *,
    team_id: str,
    turned_off: Callable[[], bool] = lambda: False,
) -> LiveResult:
    """Send one live task for a project and read DataForSEO's answer. Throttling and transient failures get a short
    bounded retry. `team_id` draws on the project's daily budget, and never reaches DataForSEO.

    Every request draws on the project's daily share of the account in the egress domain, a retry included, so
    the project cap and the account cap are one budget. `turned_off` is read after every wait and before every request, so an
    engine revoked during a wait sends nothing more. When the shared budget frees only past `MAX_PACE_SECONDS`, the
    call gives up at once rather than hold a worker. A request that timed out is not retried: DataForSEO may have
    run and billed it."""
    for attempt in range(MAX_ATTEMPTS):
        last = attempt == MAX_ATTEMPTS - 1
        DATAFORSEO_BACKOFF.wait()
        pace = pace_seconds_dataforseo(Priority.BATCH)
        if pace > MAX_PACE_SECONDS:
            return LiveResult(error=EGRESS_BUDGET_SPENT)
        if pace > 0:
            time.sleep(pace)
        if turned_off():
            return LiveResult(error=TURNED_OFF)
        try:
            response = dataforseo_request(
                "POST",
                path,
                login=settings.DATAFORSEO_LOGIN,
                password=settings.DATAFORSEO_PASSWORD,
                source=EGRESS_SOURCE,
                timeout=LIVE_TIMEOUT_SECONDS,
                priority=Priority.BATCH,
                project_id=team_id,
                json_body=[task],
                session=sessions.get(),
            )
        except DataForSEOProjectBudgetExhausted:
            return LiveResult(error=TEAM_BUDGET_SPENT)
        except DataForSEOEgressBudgetExhausted:
            if last:
                return LiveResult(error=EGRESS_BUDGET_SPENT)
            # PostHog's own budget shed the call, not the provider, so only this worker waits.
            time.sleep(RETRY_BASE_SECONDS * 2**attempt)
            continue
        except requests.RequestException as e:
            return LiveResult(error=_request_error(e))
        if response.status_code in RETRYABLE_HTTP_STATUS_CODES and not last:
            _pause_before_retry(attempt)
            continue
        if not response.ok:
            return LiveResult(error=f"http_{response.status_code}")
        try:
            body = response.json()
        except ValueError:
            return LiveResult(error="invalid_response: the body is not JSON")
        if not isinstance(body, dict):
            return LiveResult(error="invalid_response: the body is not an object")
        status = _status(body)
        if status.code in RETRYABLE_STATUS_CODES and not last:
            logger.info("aeo_dataforseo_retry", status_code=status.code, attempt=attempt)
            _pause_before_retry(attempt)
            continue
        cost = _cost(body, status.task)
        if status.code != STATUS_OK:
            return LiveResult(
                cost_usd=cost, error=f"dataforseo_{status.code}: {status.message[:MAX_ERROR_MESSAGE_LENGTH]}"
            )
        results = status.task.get("result")
        first = results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else None
        return LiveResult(result=first, cost_usd=cost)
    raise AssertionError("unreachable: the last attempt returns")
