"""Request budgets for prompt coverage reads, which apply whether or not the general API throttles are on."""

import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from django.db import connection

import structlog
from redis import Redis
from redis.exceptions import RedisError

from posthog.clickhouse.client.limit import lua_script as take_slot_lua
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.utils import execute_with_timeout
from posthog.redis import get_client
from posthog.token_bucket import BucketDecision, Budget, consume, refund

from products.aeo.backend.facade.contracts import CoverageReadRefused
from products.aeo.backend.prompt_coverage import COVERAGE_STATEMENT_TIMEOUT_MS

logger = structlog.get_logger(__name__)

# A filter change in the Prompts tab is one read, so these clear a few people working the list while bounding a
# loop of cold reads. One reader gets half the project's budget, so they can't spend all of it.
PROJECT_BUDGET = Budget(burst=120, per_hour=1200)
READER_BUDGET = Budget(burst=60, per_hour=600)

# The budgets bound how often reads start, not how many run at once, and each read runs several window
# aggregates. One reader holds at most half the project's slots, so they can't lock their teammates out.
MAX_IN_FLIGHT = 4
READER_MAX_IN_FLIGHT = 2
# No statement of an admitted read starts after the deadline, and each one stops at COVERAGE_STATEMENT_TIMEOUT_MS,
# so the read ends before its slot expires and no later read takes the slot while it still runs.
READ_DEADLINE_SECONDS = 45
IN_FLIGHT_TTL_SECONDS = 120
IN_FLIGHT_RETRY_AFTER_SECONDS = 2
UNAVAILABLE_RETRY_AFTER_SECONDS = 5
# Admission gives up on a stalled Redis this fast, rather than holding the worker for the client's default timeout.
ADMISSION_REDIS_TIMEOUT_SECONDS = 0.5


@contextmanager
def admit_coverage_read(team_id: int, user_id: int) -> Iterator[None]:
    """Holds one coverage read's place in the reader's and the project's budgets and in-flight slots while the
    block runs, and caps every statement in the block. Raises CoverageReadRefused before the read when any of
    them is full, or when Redis can't answer, as the reads are too costly to run unbounded. A child environment
    shares its parent's limits, as its reads resolve to the parent's data."""
    project_id = resolve_effective_team_id(team_id)
    client = get_client(
        socket_timeout=ADMISSION_REDIS_TIMEOUT_SECONDS, socket_connect_timeout=ADMISSION_REDIS_TIMEOUT_SECONDS
    )
    charged: list[tuple[str, Budget]] = []
    slots: list[tuple[str, str]] = []
    try:
        for key, budget in (
            (f"aeo_coverage_rate:reader:{project_id}:{user_id}", READER_BUDGET),
            (f"aeo_coverage_rate:project:{project_id}", PROJECT_BUDGET),
        ):
            decision = consume(key, budget, client=client)
            if not isinstance(decision, BucketDecision):
                raise CoverageReadRefused(UNAVAILABLE_RETRY_AFTER_SECONDS, unavailable=True)
            if not decision.allowed:
                raise CoverageReadRefused(decision.retry_after)
            charged.append((key, budget))
        for key, limit in (
            (f"aeo_coverage_in_flight:reader:{project_id}:{user_id}", READER_MAX_IN_FLIGHT),
            (f"aeo_coverage_in_flight:{project_id}", MAX_IN_FLIGHT),
        ):
            slots.append((key, _take_slot(client, key, limit)))
    except CoverageReadRefused as refused:
        _release_slots(client, slots, project_id)
        if refused.unavailable:
            # A stalled Redis would stall the refunds too, and the tokens refill on their own.
            logger.warning("aeo_coverage_budget_unavailable", project_id=project_id)
        else:
            for key, budget in charged:
                refund(key, budget)
        raise
    try:
        with (
            execute_with_timeout(COVERAGE_STATEMENT_TIMEOUT_MS),
            connection.execute_wrapper(_deadline(time.time() + READ_DEADLINE_SECONDS, project_id)),
        ):
            yield
    finally:
        _release_slots(client, slots, project_id)


def _deadline(deadline: float, project_id: int) -> Callable[..., Any]:
    def execute(run: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]) -> Any:
        if time.time() >= deadline:
            logger.warning("aeo_coverage_read_deadline_exceeded", project_id=project_id)
            raise CoverageReadRefused(UNAVAILABLE_RETRY_AFTER_SECONDS, unavailable=True)
        return run(sql, params, many, context)

    return execute


def _take_slot(client: Redis, key: str, limit: int) -> str:
    slot = uuid.uuid4().hex
    try:
        taken = client.eval(take_slot_lua, 1, key, int(time.time()), slot, limit, IN_FLIGHT_TTL_SECONDS)
    except RedisError:
        raise CoverageReadRefused(UNAVAILABLE_RETRY_AFTER_SECONDS, unavailable=True)
    if not taken:
        raise CoverageReadRefused(IN_FLIGHT_RETRY_AFTER_SECONDS)
    return slot


def _release_slots(client: Redis, slots: list[tuple[str, str]], project_id: int) -> None:
    for key, slot in slots:
        try:
            client.zrem(key, slot)
        except RedisError:
            logger.warning("aeo_coverage_slot_release_failed", project_id=project_id)
