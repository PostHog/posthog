"""The DataForSEO client for AI visibility engines, on PostHog's own account.

`post_live` sends one live task for a project and reads DataForSEO's answer, within the account's shared egress
budget and the project's own daily budget. The engines use DataForSEO's live endpoints. A run checks each prompt on a
worker thread and records it when every engine has answered, and a standard-queue task can take up to 45 minutes, so
polling the queue would hold a worker that long per prompt. Live costs more per answer and answers within about two
minutes, like the gateway engines.
"""

from __future__ import annotations

import time
from typing import Any

from django.conf import settings

import requests
import structlog

from posthog.dataclasses import frozen
from posthog.egress.dataforseo.limiter import pace_seconds_dataforseo
from posthog.egress.dataforseo.transport import DataForSEOEgressBudgetExhausted, DataForSEOJSON, dataforseo_request
from posthog.egress.limiter.policies import Priority
from posthog.rate_budgets.limiter import get_rate_budget_limiter
from posthog.rate_budgets.policies import BudgetPolicy, register_policy

from products.aeo.backend.engines import _request_error, _SharedBackoff, _ThreadSessions

logger = structlog.get_logger(__name__)

EGRESS_SOURCE = "aeo"
LIVE_TIMEOUT_SECONDS: tuple[float, float] = (10.0, 150.0)

STATUS_OK = 20000
# 40101 is the search engine failing the request, which a retry usually gets past. DataForSEO bills no failed task.
RETRYABLE_STATUS_CODES = frozenset({40101, 40202, 40209, 50000, 50301, 50401})
# A 502 or 504 can come after a live task that ran and was billed, like a timeout, so neither is sent again.
RETRYABLE_HTTP_STATUS_CODES = frozenset({429, 500, 503})
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 10
MAX_PACE_SECONDS = 60.0
MAX_ERROR_MESSAGE_LENGTH = 200

DATAFORSEO_BACKOFF = _SharedBackoff()

TEAM_BUDGET_PREFIX = "aeo_dataforseo_team"


def _team_daily_policy(_key: str) -> BudgetPolicy:
    return BudgetPolicy(limits=((int(settings.AEO_DATAFORSEO_TEAM_DAILY_CALLS), 86400.0),), in_memory_divider=4)


# One project's DataForSEO spend per day, so a project that churns its prompts or runs a raised prompt limit cannot
# take the account's whole budget from the others.
register_policy(TEAM_BUDGET_PREFIX, _team_daily_policy)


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
    """The status that decides the call: the envelope's when it failed as a whole, else the task's."""
    tasks = body.get("tasks")
    task = tasks[0] if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict) else {}
    source = body if body.get("status_code") != STATUS_OK else task
    return _CallStatus(code=source.get("status_code"), message=str(source.get("status_message") or ""), task=task)


def _cost(body: dict[str, Any], task: dict[str, Any]) -> float | None:
    for value in (task.get("cost"), body.get("cost")):
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
    return None


def _pause_before_retry(attempt: int) -> None:
    DATAFORSEO_BACKOFF.pause(RETRY_BASE_SECONDS * 2**attempt)


def _wait_for_budget() -> None:
    pace = pace_seconds_dataforseo(Priority.BATCH)
    if pace > 0:
        time.sleep(min(pace, MAX_PACE_SECONDS))


def post_live(path: str, task: dict[str, DataForSEOJSON], sessions: _ThreadSessions, *, team_id: str) -> LiveResult:
    """Send one live task for a project and read DataForSEO's answer. Throttling and transient failures get a short
    bounded retry. `team_id` draws on the project's daily budget, and never reaches DataForSEO.

    A request that timed out is not retried: DataForSEO may have run and billed it."""
    if not get_rate_budget_limiter().consume_sync(f"{TEAM_BUDGET_PREFIX}:team:{team_id}"):
        return LiveResult(error="team_budget_exhausted: the project's daily DataForSEO budget is spent")
    for attempt in range(MAX_ATTEMPTS):
        last = attempt == MAX_ATTEMPTS - 1
        DATAFORSEO_BACKOFF.wait()
        _wait_for_budget()
        try:
            response = dataforseo_request(
                "POST",
                path,
                login=settings.DATAFORSEO_LOGIN,
                password=settings.DATAFORSEO_PASSWORD,
                source=EGRESS_SOURCE,
                timeout=LIVE_TIMEOUT_SECONDS,
                priority=Priority.BATCH,
                json_body=[task],
                session=sessions.get(),
            )
        except DataForSEOEgressBudgetExhausted:
            if last:
                return LiveResult(error="egress_budget_exhausted: PostHog's DataForSEO budget is spent")
            _pause_before_retry(attempt)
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
