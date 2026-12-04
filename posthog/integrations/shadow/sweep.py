"""The shadow read coverage sweep: compare every Django row of one kind with the credentials service, once.

The command `shadow_read_integrations` enqueues the first page, because the pods that run commands cannot
sign service requests. Each task compares one page of rows in id order, then enqueues the next page with
the id cursor. A worker restart loses at most the page that was running. See "Coverage sweep" in
`posthog/integrations/README.md`.

The sweep reads past the request-path row limiter, token bucket and sample percent, and holds its own rate
with `Pacer`. It counts in the process counters of the worker and never pushes metrics.
"""

import math
import time
from collections import Counter
from collections.abc import Callable, Mapping
from enum import Enum, StrEnum

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS
from django.db.models import Max, QuerySet

import structlog
from celery import Task, shared_task
from celery.result import AsyncResult
from celery.utils.time import get_exponential_backoff_interval

from posthog.celery_queues import CeleryQueue
from posthog.dataclasses import frozen
from posthog.integrations import rollout
from posthog.integrations.backend.protocol import KindScope, RowScope, SourceRows, StorageBackend
from posthog.integrations.backend.shadow_backend import compare_one_row, shadow_service_backend
from posthog.integrations.shadow import metrics
from posthog.integrations.shadow.outcomes import ShadowOutcome
from posthog.models.integration.model import Integration
from posthog.scoping_audit import skip_team_scope_audit

logger = structlog.get_logger(__name__)

OPERATION = "sweep"
DEFAULT_ROWS_PER_SECOND = 5.0
# A page then never waits more than PAGE_SECONDS for the next one, well below the broker visibility timeout,
# after which a delayed task message is delivered a second time.
MIN_ROWS_PER_SECOND = 0.1
MAX_ROWS_PER_SECOND = 100.0
# A page holds at most this many seconds of rows at the requested rate, so that one task stays short.
PAGE_SECONDS = 20
# Also bounds the flag evaluations of a page (two for each team) and the time of a page when every
# service call runs into its 2-second timeout.
MAX_PAGE_ROWS = 100
MAX_RETRIES = 5
RETRY_BACKOFF_SECONDS = 5
MAX_RETRY_DELAY_SECONDS = 300


class StopReason(StrEnum):
    COMPLETE = "complete"
    # The loaded flag definitions show that no payload of the shadow-read flag holds the kind.
    FLAG_OFF = "flag_off"
    # The shadow-read flag does not hold the kind for the team of `--team`.
    TEAM_NOT_ENROLLED = "team_not_enrolled"
    # The flag evaluation still failed after the last retry.
    FLAG_UNAVAILABLE = "flag_unavailable"
    UNCONFIGURED = "unconfigured"


class InvalidSweep(ValueError):
    pass


class _Enrollment(Enum):
    ENROLLED = "enrolled"
    # The shadow-read flag lacks the kind. The row is skipped and the metric does not count it.
    NOT_ENROLLED = "not_enrolled"
    # The shadow-read flag holds the kind and the dual-write flag lacks it. The metric counts `dual_write_off`.
    DUAL_WRITE_OFF = "dual_write_off"


class Pacer:
    """Holds a page at or below `rows_per_second`.

    A compare starts at least one interval after the previous compare started, so a slow compare does not
    let the next compares start in a burst. Each scanned row, also a skipped one, uses one interval of the
    page, so the flag evaluations of a page of skipped rows are paced too.
    """

    def __init__(
        self,
        rows_per_second: float,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        self._interval = 1.0 / rows_per_second
        self._clock = clock
        self._sleep = sleep
        self._started_at = clock()
        self._last_start: float | None = None
        self._scanned = 0

    def scanned(self, rows: int) -> None:
        self._scanned += rows

    def wait(self) -> None:
        if self._last_start is not None:
            ahead = self._last_start + self._interval - self._clock()
            if ahead > 0:
                self._sleep(ahead)
        self._last_start = self._clock()

    def next_page_delay(self) -> float:
        """Seconds until the next page may start, so the rate holds across pages without a sleeping worker."""
        due = self._started_at + self._scanned * self._interval
        if self._last_start is not None:
            due = max(due, self._last_start + self._interval)
        return max(0.0, due - self._clock())


@frozen
class PageResult:
    # None when the chain goes on with the next page.
    stop: StopReason | None
    last_id: int | None = None
    outcomes: Mapping[str, int]
    # Rows of teams whose shadow-read flag does not hold the kind. They are not counted in the metric.
    not_enrolled: int = 0
    # Rows that were deleted between the page query and their compare.
    gone: int = 0
    next_page_delay: float = 0.0


def validate(kind: str, rows_per_second: float) -> None:
    if not kind or kind == rollout.ALL_KINDS:
        raise InvalidSweep(f"The sweep needs one kind. It refuses {rollout.ALL_KINDS!r} and an empty kind.")
    if not MIN_ROWS_PER_SECOND <= rows_per_second <= MAX_ROWS_PER_SECOND:
        raise InvalidSweep(f"rows_per_second must be from {MIN_ROWS_PER_SECOND:g} to {MAX_ROWS_PER_SECOND:g}")


def page_rows(rows_per_second: float) -> int:
    return max(1, min(MAX_PAGE_ROWS, math.floor(rows_per_second * PAGE_SECONDS)))


def _rows(kind: str, team_id: int | None) -> QuerySet[Integration]:
    rows = Integration._base_manager.using(DEFAULT_DB_ALIAS).filter(kind=kind)
    return rows if team_id is None else rows.filter(team_id=team_id)


def last_row_id(kind: str, team_id: int | None) -> int | None:
    """The highest id of the rows of the sweep when it starts. Rows created later are not swept."""
    return _rows(kind, team_id).aggregate(last=Max("id"))["last"]


def _payload_holds(kind: str) -> bool:
    named = rollout.shadow_read_payload_kinds()
    # Without loaded definitions, the flag evaluation of each team decides.
    return named is None or rollout.ALL_KINDS in named or kind in named


def _enrollments(kind: str, team_ids: list[int]) -> dict[int, _Enrollment]:
    """Reads both flags past the cache. A failed evaluation raises `RolloutUnavailable`, before any row is compared."""
    enrollments: dict[int, _Enrollment] = {}
    for team_id in team_ids:
        if not rollout.fresh_shadow_read_settings(team_id).includes(kind):
            enrollments[team_id] = _Enrollment.NOT_ENROLLED
        elif not rollout.fresh_dual_write_enabled(team_id, kind):
            enrollments[team_id] = _Enrollment.DUAL_WRITE_OFF
        else:
            enrollments[team_id] = _Enrollment.ENROLLED
    return enrollments


def run_page(
    *,
    kind: str,
    team_id: int | None,
    rows_per_second: float,
    after_id: int,
    max_id: int,
    shadow_factory: Callable[[], StorageBackend] | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> PageResult:
    """Compares the rows of one page of `kind` with an id above `after_id` and at most `max_id`.

    Raises `RolloutUnavailable`. The defaults are the shadow `ServiceBackend`, `time.monotonic` and
    `time.sleep`, looked up at each call.
    """
    if not _payload_holds(kind):
        return PageResult(stop=StopReason.FLAG_OFF, outcomes={})
    rows = _rows(kind, team_id).filter(id__gt=after_id, id__lte=max_id)
    page = list(rows.order_by("id").values_list("id", "team_id")[: page_rows(rows_per_second)])
    if not page:
        return PageResult(stop=StopReason.COMPLETE, outcomes={})

    enrollments = _enrollments(kind, list(dict.fromkeys(row_team_id for _, row_team_id in page)))
    if team_id is not None and enrollments[team_id] == _Enrollment.NOT_ENROLLED:
        return PageResult(stop=StopReason.TEAM_NOT_ENROLLED, outcomes={}, not_enrolled=len(page))
    comparer = _RowComparer(kind, shadow_factory or shadow_service_backend)
    pacer = Pacer(rows_per_second, clock=clock or time.monotonic, sleep=sleep or time.sleep)
    pacer.scanned(len(page))
    outcomes: Counter[str] = Counter()
    not_enrolled = gone = 0
    for legacy_id, row_team_id in page:
        enrollment = enrollments[row_team_id]
        if enrollment == _Enrollment.NOT_ENROLLED:
            not_enrolled += 1
            continue
        if enrollment == _Enrollment.DUAL_WRITE_OFF:
            metrics.count(kind, ShadowOutcome.DUAL_WRITE_OFF)
            outcomes[ShadowOutcome.DUAL_WRITE_OFF.value] += 1
            continue
        pacer.wait()
        outcome = comparer.compare(legacy_id, row_team_id)
        if outcome is None:
            gone += 1
        else:
            outcomes[outcome.value] += 1
    return PageResult(
        stop=None,
        last_id=page[-1][0],
        outcomes=dict(outcomes),
        not_enrolled=not_enrolled,
        gone=gone,
        next_page_delay=pacer.next_page_delay(),
    )


class _RowComparer:
    """Compares the rows of one page. It builds the shadow backend at the first compare."""

    def __init__(self, kind: str, shadow_factory: Callable[[], StorageBackend]) -> None:
        self._kind = kind
        self._scope = RowScope(kinds=(KindScope(kind=kind),), source_rows=SourceRows.INCLUDE)
        self._shadow_factory = shadow_factory
        self._shadow: StorageBackend | None = None

    def compare(self, legacy_id: int, team_id: int) -> ShadowOutcome | None:
        """The counted outcome, or None when the row is gone, or moved to another kind or team."""
        # Read each row just before its compare, so a write during the page does not show as a difference.
        # The team must stay the one whose flags the page checked.
        record = _rows(self._kind, team_id).filter(id=legacy_id).first()
        if record is None:
            return None
        try:
            if self._shadow is None:
                self._shadow = self._shadow_factory()
            return compare_one_row(record, self._shadow, self._scope, operation=OPERATION)
        except Exception as error:
            # The error message can hold credential values, so the log names the error type only.
            logger.warning(
                "integrations_shadow_sweep_row_failed",
                team_id=record.team_id,
                legacy_id=legacy_id,
                kind=self._kind,
                error_type=type(error).__name__,
            )
            metrics.count(self._kind, ShadowOutcome.ERROR)
            return ShadowOutcome.ERROR


def start_sweep(*, kind: str, team_id: int | None, rows_per_second: float) -> AsyncResult:
    """Validates the sweep and enqueues its first page. Raises `InvalidSweep`."""
    validate(kind, rows_per_second)
    return shadow_read_sweep_page.apply_async(
        kwargs={"kind": kind, "team_id": team_id, "rows_per_second": rows_per_second}
    )


# Outcomes of a row that the service answered and the compare judged. Every other outcome is a row
# that the sweep did not compare.
COMPARED_OUTCOMES = frozenset(
    {
        ShadowOutcome.MATCH,
        ShadowOutcome.MISMATCH,
        ShadowOutcome.MISSING_IN_SERVICE,
        ShadowOutcome.EXTRA_IN_SERVICE,
        ShadowOutcome.SERVICE_BEHIND,
        ShadowOutcome.SERVICE_AHEAD,
        ShadowOutcome.UNREADABLE,
    }
)


def _coverage(stop: StopReason, totals: Mapping[str, int]) -> dict[str, int | bool]:
    compared = sum(count for outcome, count in totals.items() if outcome in COMPARED_OUTCOMES)
    not_compared = sum(totals.values()) - compared
    # `complete` only means that the scan reached the last row. Full coverage also needs a compare of each
    # enrolled row.
    return {
        "compared": compared,
        "not_compared": not_compared,
        "full_coverage": stop == StopReason.COMPLETE and not not_compared,
    }


@shared_task(bind=True, ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value, max_retries=MAX_RETRIES)
@skip_team_scope_audit
def shadow_read_sweep_page(
    self: Task,
    kind: str,
    team_id: int | None = None,
    rows_per_second: float = DEFAULT_ROWS_PER_SECOND,
    after_id: int = 0,
    outcomes: dict[str, int] | None = None,
    not_enrolled: int = 0,
    gone: int = 0,
    pages: int = 0,
    max_id: int | None = None,
    sweep_id: str | None = None,
) -> None:
    """Compares one page, then enqueues the next one. The arguments after `rows_per_second` carry the chain.

    `sweep_id` is the id of the first task, which the command prints. `max_id` is the highest row id when the
    first page ran.
    """
    totals: Counter[str] = Counter(outcomes or {})
    ids = {
        "sweep_id": sweep_id or self.request.id,
        "kind": kind,
        "team_id": team_id,
        "rows_per_second": rows_per_second,
    }

    def finish(stop: StopReason, *, last_id: int | None) -> None:
        logger.info(
            "integrations_shadow_sweep_finished",
            **ids,
            stop=stop.value,
            pages=pages,
            last_id=last_id,
            outcomes=dict(sorted(totals.items())),
            **_coverage(stop, totals),
            not_enrolled=not_enrolled,
            gone=gone,
        )

    if not settings.CREDENTIALS_SERVICE_URL:
        finish(StopReason.UNCONFIGURED, last_id=after_id)
        return
    validate(kind, rows_per_second)
    if max_id is None:
        max_id = last_row_id(kind, team_id)
        if max_id is None:
            finish(StopReason.COMPLETE, last_id=after_id)
            return
    try:
        result = run_page(kind=kind, team_id=team_id, rows_per_second=rows_per_second, after_id=after_id, max_id=max_id)
    except rollout.RolloutUnavailable:
        attempt = self.request.retries
        if attempt >= self.max_retries:
            finish(StopReason.FLAG_UNAVAILABLE, last_id=after_id)
            return
        logger.warning("integrations_shadow_sweep_flag_unavailable", **ids, after_id=after_id, attempt=attempt)
        # A retry runs the same page again, with the same `max_id`. No row of it was compared, because the
        # flags come first.
        raise self.retry(
            kwargs={**self.request.kwargs, "max_id": max_id, "sweep_id": ids["sweep_id"]},
            countdown=get_exponential_backoff_interval(
                factor=RETRY_BACKOFF_SECONDS, retries=attempt, maximum=MAX_RETRY_DELAY_SECONDS, full_jitter=True
            ),
        )

    totals.update(result.outcomes)
    not_enrolled += result.not_enrolled
    gone += result.gone
    if result.stop is not None:
        finish(result.stop, last_id=after_id)
        return
    pages += 1
    logger.info("integrations_shadow_sweep_page", **ids, page=pages, last_id=result.last_id)
    shadow_read_sweep_page.apply_async(
        kwargs={
            **ids,
            "after_id": result.last_id,
            "outcomes": dict(totals),
            "not_enrolled": not_enrolled,
            "gone": gone,
            "pages": pages,
            "max_id": max_id,
        },
        countdown=result.next_page_delay,
    )
