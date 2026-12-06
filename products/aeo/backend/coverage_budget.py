"""Request budgets for prompt coverage reads, which apply whether or not the general API throttles are on."""

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import structlog
from redis.exceptions import RedisError

from posthog.clickhouse.client.limit import lua_script as take_slot_lua
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.redis import get_client
from posthog.token_bucket import BucketDecision, Budget, consume, refund

from products.aeo.backend.facade.contracts import CoverageReadRefused

logger = structlog.get_logger(__name__)

# A filter change in the Prompts tab is one read, so these clear a few people working the list while bounding a
# loop of cold reads. One reader gets half the project's budget, so they can't spend all of it.
PROJECT_BUDGET = Budget(burst=120, per_hour=1200)
READER_BUDGET = Budget(burst=60, per_hour=600)

# The budgets bound how often reads start, not how many run at once, and each read runs several window
# aggregates. A slot outlives the reads' statement timeouts, so one a crashed worker leaves behind expires.
MAX_IN_FLIGHT = 4
IN_FLIGHT_TTL_SECONDS = 60
IN_FLIGHT_RETRY_AFTER_SECONDS = 2
UNAVAILABLE_RETRY_AFTER_SECONDS = 5


@contextmanager
def admit_coverage_read(team_id: int, user_id: int) -> Iterator[None]:
    """Holds one coverage read's place in the reader's and the project's budgets and in the project's in-flight
    slots. Raises CoverageReadRefused before the read when any of them is full, or when Redis can't answer, as
    the reads are too costly to run unbounded. A child environment shares its parent's limits, as its reads
    resolve to the parent's data."""
    project_id = resolve_effective_team_id(team_id)
    charged: list[tuple[str, Budget]] = []
    try:
        for key, budget in (
            (f"aeo_coverage_rate:reader:{project_id}:{user_id}", READER_BUDGET),
            (f"aeo_coverage_rate:project:{project_id}", PROJECT_BUDGET),
        ):
            decision = consume(key, budget)
            if not isinstance(decision, BucketDecision):
                raise CoverageReadRefused(UNAVAILABLE_RETRY_AFTER_SECONDS, unavailable=True)
            if not decision.allowed:
                raise CoverageReadRefused(decision.retry_after)
            charged.append((key, budget))
        slot = _take_slot(project_id)
    except CoverageReadRefused as refused:
        for key, budget in charged:
            refund(key, budget)
        if refused.unavailable:
            logger.warning("aeo_coverage_budget_unavailable", project_id=project_id)
        raise
    try:
        yield
    finally:
        _release_slot(project_id, slot)


def _slots_key(project_id: int) -> str:
    return f"aeo_coverage_in_flight:{project_id}"


def _take_slot(project_id: int) -> str:
    slot = uuid.uuid4().hex
    try:
        taken = get_client().eval(
            take_slot_lua, 1, _slots_key(project_id), int(time.time()), slot, MAX_IN_FLIGHT, IN_FLIGHT_TTL_SECONDS
        )
    except RedisError:
        raise CoverageReadRefused(UNAVAILABLE_RETRY_AFTER_SECONDS, unavailable=True)
    if not taken:
        raise CoverageReadRefused(IN_FLIGHT_RETRY_AFTER_SECONDS)
    return slot


def _release_slot(project_id: int, slot: str) -> None:
    try:
        get_client().zrem(_slots_key(project_id), slot)
    except RedisError:
        # The slot expires on its own, and the read already finished.
        logger.warning("aeo_coverage_slot_release_failed", project_id=project_id)
