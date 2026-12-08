"""Evaluation of due metrics alerts on the shared alerts platform.

Each check sends its PromQL expression to Snuffle as one instant query, at the check's due time
held back to where the team's ingestion has reached. Each series the query returns is compared with the
condition. Under grouping by result labels, each distinct set of grouping label values is a group.
Without grouping, the alert has one group that breaches when any series does.

An alert that fires on N of its last M checks reads those M checks as one range query, at the check
interval, ending at the same instant. Each group's earlier breaches come from the earlier steps, so the
alert fires once the condition has held for the window, as `for:` does in Prometheus. A step where a
group has no breaching series counts as clear, because Prometheus resets a pending alert whose series
stops matching. A group missing now keeps its earlier breaches, so it is judged like a group that
cleared now. Each group also reports the earlier steps it had no series in at all, which an alert that
treats missing data as breaching counts as breaches.

Both queries send the check interval as the step. Snuffle sizes a MetricsQL rollup that names no window,
such as `increase(x)`, from the step, so the same alert measures the same value whatever its window.

A series the query no longer returns resolves its group, as in Prometheus, once the partition
checkpoint shows every ingestion partition has passed the instant the check read. A team's samples
spread over those partitions, so without the checkpoint a missing series could be one a lagging
partition has not written yet, and resolving it would read lag as recovery. Then the group keeps its
state, bounded: a group missing for `ABSENT_RESOLVE_AFTER` while the team's ingestion is fresh
resolves, which no lag that leaves the team fresh explains, and which frees its slot under
`max_instances`. A series whose value is not a number always keeps its group's state.

A check never reads behind the instant its configuration last read, because a breach between the
two instants would read as recovery. A check behind that floor waits for a later tick.

This reads and decides. It writes only the read floors, which a retried attempt reads at, not
behind, so it makes the same decisions. The platform records the outcomes in its own activity.
"""

import json
import math
import time
import operator
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from django.conf import settings

import structlog
from pydantic import ValidationError

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.dataclasses import frozen
from posthog.models import Team

from products.alerts_platform.backend.facade.api import due_checks, has_incident_destination, slot_of
from products.alerts_platform.backend.facade.contracts import (
    AlertDeliveryRequest,
    GroupingMode,
    InstanceCheckState,
    PlatformAlertCheckInput,
    PlatformAlertOutcome,
    SourceBatchEvaluation,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import OnMissingData, PlatformAlertState
from products.alerts_platform.backend.facade.fair_share_pool import (
    FairSharePool,
    release_token,
    take_token,
    wait_for_token,
)
from products.alerts_platform.backend.facade.grouping import (
    GroupObservation,
    bounded_grouping_key,
    decide_groups,
    delivery_parts,
    muted_value,
)
from products.alerts_platform.backend.facade.lifecycle import (
    NOTIFICATION_EVENT_KINDS,
    PLATFORM_DEFAULT_ALERT_POLICY,
    AlertSnapshot,
    AlertState,
    CheckInput,
    NotificationAction,
    decide_firing_episode,
    decide_incident_action,
    evaluate_alert_check,
)
from products.alerts_platform.backend.facade.parallel_queries import StartedQuery, rotation_start, run_queries
from products.alerts_platform.backend.facade.payload import MAX_BATCH_PAYLOAD_BYTES, payload_bytes
from products.alerts_platform.backend.facade.platform_metrics import (
    increment_checks,
    increment_checks_deferred,
    increment_checks_skipped,
    increment_state_transition,
    record_batch_duration,
    record_ingestion_checkpoint_lag,
    safe_record,
)
from products.alerts_platform.backend.facade.scheduling import is_utc_datetime_blocked, parse_blocked_windows_tuples
from products.metrics.backend.alerts.destinations import EVENT_IDS_BY_INCIDENT_ACTION, EVENT_IDS_BY_KIND
from products.metrics.backend.alerts.freshness import (
    TRANSPORT_MARGIN_SECONDS,
    IngestionReach,
    fetch_metrics_freshness,
    fetch_partition_checkpoint,
)
from products.metrics.backend.alerts.read_floor import raise_read_floors, read_floors
from products.metrics.backend.alerts.source_config import MetricsPlatformAlertCondition, MetricsPlatformAlertConfig
from products.metrics.backend.alerts.wording import alert_url
from products.metrics.backend.promql import PromQLQueryError, snuffle_payload
from products.metrics.backend.query_counts import record_promql_queries

logger = structlog.get_logger(__name__)

SOURCE: Final = SourceKind.METRICS
POLICY: Final = PLATFORM_DEFAULT_ALERT_POLICY

# The batch's query time, which `EVALUATE_START_TO_CLOSE` in the workflow sits above. A check the
# budget has no room for keeps its due time for a later tick.
BATCH_QUERY_BUDGET_SECONDS: Final = 25
# No single query may spend the whole budget, or the first slow one starves the rest.
MAX_QUERY_SECONDS: Final = 10
# Below this there is no point starting another query.
MIN_QUERY_SECONDS: Final = 2
FRESHNESS_QUERY_SECONDS: Final = 5
# How long a batch waits for its first token. Every tick starts its batches at once, so the pool is
# fullest at the start of the minute, and it frees a token each time a query ends.
FIRST_TOKEN_WAIT_SECONDS: Final = 5
QUERY_POOL_KEY: Final = "alerts:platform:metrics:queries"
# Covers the longest query, and the two freshness reads the batch's first token is held for. Each
# read can take its own limit plus the transport margin of its ClickHouse client.
QUERY_TOKEN_LEASE_SECONDS: Final = max(MAX_QUERY_SECONDS, 2 * (FRESHNESS_QUERY_SECONDS + TRANSPORT_MARGIN_SECONDS)) + 5
BATCH_POOL_KEY: Final = "alerts:platform:metrics:batch-slots"
# Outlasts the evaluation activity's run, so a slot frees before its batch ends only when a worker
# died mid-batch.
BATCH_SLOT_LEASE_SECONDS: Final = 90
# Ten times the most groups a configuration can hold. A query past it is refused before its series
# are judged, so one high-cardinality expression cannot exhaust the worker.
MAX_SERIES: Final = 1000
# Bounds the response a check reads, so a long window over many series cannot exhaust the worker. An hour
# of checks over `MAX_SERIES` series with short labels is about 3 MB.
MAX_RESPONSE_BYTES: Final = 8_000_000
# Applies only without a partition checkpoint. Far past any partition lag that leaves the team fresh,
# and short enough that groups which stopped reporting cannot hold every instance slot.
ABSENT_RESOLVE_AFTER: Final = timedelta(hours=1)

_UNEXPECTED_ERROR: Final = "Alert check failed unexpectedly. PostHog has been notified."
_INVALID_CONFIG: Final = "The alert's configuration is no longer valid. Edit the alert to fix it."
_TOO_MANY_SERIES: Final = (
    f"The query returned more than {MAX_SERIES} series. Aggregate it, for example with sum by (...)."
)

_COMPARE: Final[dict[str, Callable[[float, float], bool]]] = {
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "eq": operator.eq,
    "ne": operator.ne,
}

Decision = tuple[PlatformAlertOutcome, AlertDeliveryRequest | None]


@frozen
class _Read:
    check: PlatformAlertCheckInput
    config: MetricsPlatformAlertConfig
    at: datetime
    # Only a checkpoint shows every partition has written the steps the query reads. Without one, a
    # step with no series may still be on its way, so a returned group's gaps are not counted as breaches.
    gaps_verified: bool = False


@frozen
class _Sample:
    labels: dict[str, str]
    # None for a sample that is not a number, such as the result of 0/0.
    value: float | None


@frozen
class _Observed:
    observations: list[GroupObservation]
    # Groups held without a verdict, because a series had no number.
    unknown: frozenset[str]
    # For each earlier check, newest first, the groups that had a breaching series.
    prior: list[frozenset[str]]
    # For each earlier check, newest first, the groups that had any series. Empty unless the alert is Breaching.
    present: list[frozenset[str]]
    duration_ms: int


def evaluate_metrics_alert_batch(
    team_id: int, slot: str, cutoff: datetime, *, chunk: int = 0, chunks: int = 1
) -> SourceBatchEvaluation:
    """Evaluates one batch key of metrics alerts against the tick's cutoff."""
    started_at = time.monotonic()
    checks = due_checks(team_id, SOURCE.value, slot, cutoff, chunk=chunk, chunks=chunks)
    if not checks:
        return SourceBatchEvaluation(outcomes=(), deliveries=())
    team = Team.objects.filter(id=team_id).first()
    if team is None:
        # Counted, because these checks stay due and nothing else would say why they never ran.
        for _ in checks:
            safe_record(increment_checks_skipped, SOURCE.value, "team_missing")
        return SourceBatchEvaluation(outcomes=(), deliveries=())

    # A batch holds an evaluation worker slot while it runs, so the batch pool keeps metrics from
    # taking the slots other sources need. A batch it turns away records nothing, so its checks stay
    # due and a later tick finds them again.
    batch_pool = _batch_pool()
    batch_slot = take_token(batch_pool, team_id)
    if batch_slot is None:
        return _deferred(team_id, slot, checks)
    try:
        # The first query token also covers the freshness reads, so a batch the query pool turns
        # away reads nothing.
        query_pool = _query_pool()
        token = wait_for_token(query_pool, team_id, until=started_at + FIRST_TOKEN_WAIT_SECONDS)
        if token is None:
            return _deferred(team_id, slot, checks)
        try:
            checkpoint = _read_instant(fetch_partition_checkpoint, team)
            reach = IngestionReach(
                checkpoint=checkpoint,
                newest_point=None if checkpoint is not None else _read_instant(fetch_metrics_freshness, team),
            )
        finally:
            release_token(query_pool, token)
        if checkpoint is not None:
            safe_record(
                record_ingestion_checkpoint_lag, SOURCE.value, max(0, int((cutoff - checkpoint).total_seconds()))
            )
        return _evaluate_admitted(
            team, slot, checks, pool=query_pool, reach=reach, cutoff=cutoff, started_at=started_at
        )
    finally:
        release_token(batch_pool, batch_slot)


def _deferred(team_id: int, slot: str, checks: Sequence[PlatformAlertCheckInput]) -> SourceBatchEvaluation:
    logger.info("Deferred a platform metrics batch over the pool limit", team_id=team_id, slot=slot)
    safe_record(increment_checks_deferred, SOURCE.value, len(checks))
    return SourceBatchEvaluation(outcomes=(), deliveries=(), omitted=len(checks))


def _batch_pool() -> FairSharePool:
    return FairSharePool(
        key=BATCH_POOL_KEY,
        limit=settings.ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_BATCHES,
        lease_seconds=BATCH_SLOT_LEASE_SECONDS,
    )


def _query_pool() -> FairSharePool:
    return FairSharePool(
        key=QUERY_POOL_KEY,
        limit=settings.ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_QUERIES,
        lease_seconds=QUERY_TOKEN_LEASE_SECONDS,
    )


def _evaluate_admitted(
    team: Team,
    slot: str,
    checks: Sequence[PlatformAlertCheckInput],
    *,
    pool: FairSharePool,
    reach: IngestionReach,
    cutoff: datetime,
    started_at: float,
) -> SourceBatchEvaluation:
    floors = read_floors(team.id, [str(check.id) for check in checks])
    deadline = started_at + BATCH_QUERY_BUDGET_SECONDS
    decided: list[Decision] = []
    pending: list[_Read] = []
    behind_floor = 0
    start = rotation_start(len(checks), cutoff)
    for check in [*checks[start:], *checks[:start]]:
        at = reach.evaluation_time(check.next_check_at or cutoff)
        floor = floors.get(str(check.id))
        if floor is not None and at < floor:
            behind_floor += 1
            continue
        try:
            config = MetricsPlatformAlertConfig.model_validate(check.source_config)
        except ValidationError:
            # Saved through the same model, so this is a config an older version accepted.
            decided.append(
                _failed(check, _INVALID_CONFIG, transient=False, now=cutoff, muted=_muted(check, cutoff, team))
            )
            continue
        pending.append(_Read(check=check, config=config, at=at, gaps_verified=reach.checkpoint is not None))

    observed: dict[int, _Observed] = {}
    reads: dict[str, datetime] = {}

    def observe(index: int, timeout_seconds: float) -> None:
        observed[index] = _observe(team, pending[index], timeout_seconds)

    def decide(started: StartedQuery) -> None:
        read = pending[started.index]
        decided.append(_decide(team, read, started, observed.pop(started.index, None), now=cutoff, reach=reach))
        reads[str(read.check.id)] = read.at

    run = run_queries(
        len(pending),
        observe,
        decide,
        pool=pool,
        team_id=team.id,
        concurrency=settings.ALERTS_PLATFORM_METRICS_QUERIES_PER_BATCH,
        deadline=deadline,
        first_token_by=deadline,
        max_query_seconds=MAX_QUERY_SECONDS,
        min_query_seconds=MIN_QUERY_SECONDS,
    )
    # One write for the batch rather than one per query, because queries that read the same metric
    # would otherwise contend for its row and drop counts on the lock timeout.
    record_promql_queries(team, [pending[started.index].config.query for started in run.started])
    evaluation = _collect(
        decided,
        team_id=team.id,
        slot=slot,
        past_budget=run.unstarted,
        behind_floor=behind_floor,
    )
    # Only a recorded verdict sets a floor. A failed query read nothing, and a check cut from the
    # payload keeps its due time.
    raise_read_floors(
        team.id,
        {
            key: reads[key]
            for outcome in evaluation.outcomes
            if outcome.failure is None and (key := str(outcome.configuration_id)) in reads
        },
        now=cutoff,
    )
    safe_record(record_batch_duration, SOURCE.value, int((time.monotonic() - started_at) * 1000))
    return evaluation


def _read_instant(fetch: Callable[..., datetime | None], team: Team) -> datetime | None:
    try:
        return fetch(team, max_execution_time=FRESHNESS_QUERY_SECONDS)
    except Exception:
        # Without the read the batch still runs, at its due time or the other read's instant.
        logger.exception(
            "Failed to fetch how far metrics ingestion has reached",
            team_id=team.id,
            read=getattr(fetch, "__name__", repr(fetch)),
        )
        return None


def _in_quiet_hours(check: PlatformAlertCheckInput, now: datetime, tz_name: str) -> bool:
    try:
        return is_utc_datetime_blocked(now, tz_name, parse_blocked_windows_tuples(check.schedule_restriction))
    except Exception:
        # A restriction that cannot be read must not hold back a breach.
        logger.exception("Unparseable schedule restriction on a metrics alert", check_id=str(check.id))
        return False


def _muted(check: PlatformAlertCheckInput, now: datetime, team: Team) -> bool:
    return _in_quiet_hours(check, now, team.timezone)


def _observe(team: Team, read: _Read, timeout_seconds: float) -> _Observed:
    """Runs on a query thread, so it must not read Postgres. It keeps only each group's verdict, so
    the batch drops each response's samples as soon as its query returns."""
    started_at = time.monotonic()
    steps = _query(
        team,
        read.config.query,
        at=read.at,
        periods=read.check.evaluation_periods,
        interval=timedelta(minutes=read.check.check_interval_minutes),
        timeout_seconds=timeout_seconds,
    )
    duration_ms = int((time.monotonic() - started_at) * 1000)
    prior = _breaching_keys(read.check, read.config.condition, steps[1:])
    # Only Breaching counts the steps a group was missing from, so other alerts skip the second pass.
    counts_gaps = read.check.on_missing_data == OnMissingData.BREACHING
    present = _present_keys(read.check, steps[1:]) if counts_gaps else []
    # A group gone long enough for `_absent` to trust its absence keeps its gaps without a checkpoint.
    observations, unknown = _observations(
        read.check, read.config.condition, steps[0], prior=prior, present=present if read.gaps_verified else []
    )
    return _Observed(observations=observations, unknown=unknown, prior=prior, present=present, duration_ms=duration_ms)


def _decide(
    team: Team,
    read: _Read,
    started: StartedQuery,
    observed: _Observed | None,
    *,
    now: datetime,
    reach: IngestionReach,
) -> Decision:
    check = read.check
    muted = _muted(check, now, team)
    if isinstance(started.error, PromQLQueryError):
        return _failed(check, str(started.error), transient=started.error.transient, now=now, muted=muted)
    if observed is None:
        logger.error("Failed to evaluate a metrics alert", check_id=str(check.id), exc_info=started.error)
        return _failed(check, _UNEXPECTED_ERROR, transient=True, now=now, muted=muted)
    observations, unknown, prior, present = observed.observations, observed.unknown, observed.prior, observed.present
    decision = decide_groups(
        check,
        observations,
        snapshot_of=lambda instance, prior: _snapshot(check, instance, prior),
        policy=POLICY,
        now=now,
        muted=muted,
        absent=lambda key: _absent(check, key, unknown=unknown, now=now, reach=reach, prior=prior, present=present),
    )
    for verdict in decision.verdicts:
        safe_record(increment_checks, SOURCE.value, verdict.outcome.notification.value)
        if verdict.snapshot.state != verdict.outcome.new_state:
            safe_record(
                increment_state_transition, SOURCE.value, verdict.snapshot.state.value, verdict.outcome.new_state.value
            )
    recorded = decision.as_outcome(
        configuration_id=check.id,
        evaluation_key=_evaluation_key(check, now),
        grouping=check.grouping,
        query_duration_ms=observed.duration_ms,
        results_cut=False,
    )
    moves = {
        verdict.group.grouping_key: _Move(
            before=verdict.snapshot.state,
            after=verdict.outcome.new_state,
            firing_started_at=verdict.snapshot.firing_started_at,
            failed_while_firing=verdict.snapshot.failed_while_firing,
        )
        for verdict in decision.verdicts
    }
    sends_messages = any(verdict.outcome.notification != NotificationAction.NONE for verdict in decision.verdicts)
    return recorded, _request(check, recorded, moves, sends_messages=sends_messages)


def _query(
    team: Team, expr: str, *, at: datetime, periods: int, interval: timedelta, timeout_seconds: float
) -> list[list[_Sample]]:
    """The series the query returns at `at` and at each of the `periods - 1` checks before it, newest first."""
    if periods <= 1:
        return [
            _instant_samples(
                _snuffle(
                    team,
                    "/api/v1/query",
                    {"query": expr, "time": str(at.timestamp()), "step": f"{int(interval.total_seconds())}s"},
                    timeout_seconds,
                )
            )
        ]
    step_seconds = int(interval.total_seconds())
    start = at - interval * (periods - 1)
    data = _snuffle(
        team,
        "/api/v1/query_range",
        {"query": expr, "start": str(start.timestamp()), "end": str(at.timestamp()), "step": f"{step_seconds}s"},
        timeout_seconds,
    )
    if data.get("resultType") != "matrix":
        raise PromQLQueryError(
            f"A metrics alert query must return an instant vector or a scalar, not a {data.get('resultType')}."
        )
    result: list[Any] = data.get("result") or []
    if len(result) > MAX_SERIES:
        raise PromQLQueryError(_TOO_MANY_SERIES)
    steps: list[list[_Sample]] = [[] for _ in range(periods)]
    for series in result:
        labels = {str(key): str(value) for key, value in (series.get("metric") or {}).items()}
        for timestamp, raw in series.get("values") or []:
            # Snuffle aligns each point to a step that ends at `at`, so the offset is a whole number of steps.
            index = round((at.timestamp() - float(timestamp)) / step_seconds)
            if 0 <= index < periods:
                steps[index].append(_Sample(labels=labels, value=_number(raw)))
    return steps


def _snuffle(team: Team, path: str, data: dict[str, str], timeout_seconds: float) -> dict[str, Any]:
    payload = snuffle_payload(
        team,
        "POST",
        path,
        data={**data, "timeout": f"{int(timeout_seconds)}s"},
        timeout=timeout_seconds,
        ch_user=ClickHouseUser.ALERTS_PLATFORM_METRICS,
        max_bytes=MAX_RESPONSE_BYTES,
        # Counted once per batch, on the activity's own thread.
        record_query=False,
    )
    return payload.get("data") or {}


def _instant_samples(data: dict[str, Any]) -> list[_Sample]:
    result_type = data.get("resultType")
    result: Any = data.get("result")
    if result_type == "scalar":
        return [_Sample(labels={}, value=_number(result[1]))] if result else []
    if result_type != "vector":
        raise PromQLQueryError(f"A metrics alert query must return an instant vector or a scalar, not a {result_type}.")
    if len(result or []) > MAX_SERIES:
        raise PromQLQueryError(_TOO_MANY_SERIES)
    samples: list[_Sample] = []
    for series in result or []:
        # `__name__` stays, so an alert can group by it.
        labels = {str(key): str(value) for key, value in (series.get("metric") or {}).items()}
        sample = series.get("value") or [None, None]
        samples.append(_Sample(labels=labels, value=_number(sample[1])))
    return samples


def _number(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _breached(condition: MetricsPlatformAlertCondition, value: float | None) -> bool | None:
    """Whether a sample breaches, or None when its value reaches no verdict."""
    if condition.kind == "present":
        return True
    # The config model requires both for a threshold condition.
    if value is None or condition.operator is None or condition.threshold is None:
        return None
    return _COMPARE[condition.operator](value, condition.threshold)


def _absent(
    check: PlatformAlertCheckInput,
    key: str,
    *,
    unknown: frozenset[str],
    now: datetime,
    reach: IngestionReach,
    prior: Sequence[frozenset[str]] = (),
    present: Sequence[frozenset[str]] = (),
) -> GroupObservation | None:
    """A missing group's verdict, as the module docstring explains. None holds its state."""
    if key in unknown:
        return None
    last_seen_at = check.instance(key).last_seen_at
    held_long_enough = (
        reach.newest_point is not None and last_seen_at is not None and now - last_seen_at >= ABSENT_RESOLVE_AFTER
    )
    if reach.checkpoint is None and not held_long_enough:
        return None
    return GroupObservation(
        grouping_key=key,
        current_breached=False,
        prior_breached=tuple(key in step for step in prior),
        prior_missing=tuple(key not in step for step in present),
    )


def _observations(
    check: PlatformAlertCheckInput,
    condition: MetricsPlatformAlertCondition,
    samples: Sequence[_Sample],
    *,
    prior: Sequence[frozenset[str]] = (),
    present: Sequence[frozenset[str]] = (),
) -> tuple[list[GroupObservation], frozenset[str]]:
    """One observation per sample, leaving out the groups held without a verdict, and those groups' keys.

    A group with a sample that has no number is held, unless another of its samples breaches. A healthy
    sample beside it does not show that the unknown one recovered.
    """
    observations: list[GroupObservation] = []
    unknown: set[str] = set()
    # Series of one group share its history, so an ungrouped alert with many series builds it once.
    histories: dict[str, tuple[tuple[bool, ...], tuple[bool, ...]]] = {}
    for sample in samples:
        key, labels = _group_of(check, sample)
        breached = _breached(condition, sample.value)
        if breached is None:
            unknown.add(key)
            continue
        if key not in histories:
            histories[key] = (tuple(key in step for step in prior), tuple(key not in step for step in present))
        prior_breached, prior_missing = histories[key]
        observations.append(
            GroupObservation(
                grouping_key=key,
                current_breached=breached,
                prior_breached=prior_breached,
                value=sample.value,
                labels=labels,
                prior_missing=prior_missing,
            )
        )
    breaching = {observation.grouping_key for observation in observations if observation.current_breached}
    held = frozenset(unknown - breaching)
    kept = [observation for observation in observations if observation.grouping_key not in held]
    # An announced firing the query still returns is reported as still firing, which notifies nothing,
    # so the platform records it as seen and its absence hold counts from this check. An unannounced
    # one is left out, because a breach would announce it on a value that reached no verdict.
    # A full window of breaches, so an alert that needs N of M breaches stays firing too.
    kept.extend(
        GroupObservation(grouping_key=key, current_breached=True, prior_breached=(True,) * len(prior))
        for key in held
        if _announced(check, key)
    )
    return kept, held


def _breaching_keys(
    check: PlatformAlertCheckInput, condition: MetricsPlatformAlertCondition, steps: Sequence[Sequence[_Sample]]
) -> list[frozenset[str]]:
    """For each earlier step, newest first, the groups that had a breaching series."""
    # One string per group across the steps, so a long evaluation window does not hold a copy of
    # every key for every step.
    keys: dict[str, str] = {}
    return [
        frozenset(
            keys.setdefault(key, key)
            for key in (_group_of(check, sample)[0] for sample in step if _breached(condition, sample.value))
        )
        for step in steps
    ]


def _present_keys(check: PlatformAlertCheckInput, steps: Sequence[Sequence[_Sample]]) -> list[frozenset[str]]:
    """For each earlier step, newest first, the groups that had any series, with a number or not."""
    # The single group's key is always empty, so skip copying every series' labels at every step.
    if check.grouping.mode == GroupingMode.SINGLE:
        return [frozenset({""}) if step else frozenset() for step in steps]
    return [frozenset(_group_of(check, sample)[0] for sample in step) for step in steps]


def _group_of(check: PlatformAlertCheckInput, sample: _Sample) -> tuple[str, dict[str, str]]:
    """The instance key of the group a sample belongs to, and the labels the group reports."""
    if check.grouping.mode == GroupingMode.BY_RESULT_LABELS:
        labels = {key: sample.labels.get(key, "") for key in check.grouping.keys}
        return _grouping_key_of(labels), labels
    return "", {key: value for key, value in sample.labels.items() if key != "__name__"}


def _announced(check: PlatformAlertCheckInput, key: str) -> bool:
    """Whether a group fires and has announced it, the same test the lifecycle machine applies."""
    instance = check.instance(key)
    return (
        instance.state == PlatformAlertState.FIRING.value
        and instance.firing_started_at is not None
        and instance.last_notified_at is not None
        and instance.last_notified_at >= instance.firing_started_at
    )


def _grouping_key_of(labels: dict[str, str]) -> str:
    """The instance key for one group's label values."""
    return bounded_grouping_key(json.dumps(labels, sort_keys=True, separators=(",", ":")))


def _evaluation_key(check: PlatformAlertCheckInput, now: datetime) -> str:
    return f"slot:{slot_of(check.next_check_at, now)}"


def _snapshot(
    check: PlatformAlertCheckInput, instance: InstanceCheckState, prior: tuple[bool, ...] = ()
) -> AlertSnapshot:
    return AlertSnapshot(
        state=AlertState(instance.state),
        cooldown=timedelta(minutes=check.cooldown_minutes),
        last_notified_at=instance.last_notified_at,
        snooze_until=instance.snooze_until,
        consecutive_failures=check.consecutive_failures,
        evaluation_periods=check.evaluation_periods,
        datapoints_to_alarm=check.datapoints_to_alarm,
        recent_events_breached=prior,
        firing_started_at=instance.firing_started_at,
        failed_while_firing=instance.failed_while_firing,
        failed_without_data=instance.failed_without_data,
    )


def _failed(check: PlatformAlertCheckInput, message: str, *, transient: bool, now: datetime, muted: bool) -> Decision:
    """A check that reached no verdict. The machine counts it toward BROKEN unless it is transient."""
    snapshot = _snapshot(check, check.instance())
    outcome = evaluate_alert_check(
        snapshot,
        CheckInput(threshold_breached=False, error_message=message, is_transient_error=transient, muted=muted),
        now,
        policy=POLICY,
    )
    safe_record(increment_checks, SOURCE.value, outcome.notification.value)
    recorded = PlatformAlertOutcome.ungrouped(
        configuration_id=check.id,
        evaluation_key=_evaluation_key(check, now),
        consecutive_failures=outcome.consecutive_failures,
        kind=NOTIFICATION_EVENT_KINDS[outcome.notification],
        new_state=outcome.new_state.value,
        notified=outcome.update_last_notified_at,
        failed=True,
        firing_episode=decide_firing_episode(snapshot, outcome, now, policy=POLICY),
        muted_notification=muted_value(outcome),
        error_message=outcome.error_message,
        disable=outcome.disable,
    )
    return recorded, _request(
        check,
        recorded,
        {
            "": _Move(
                before=snapshot.state,
                after=outcome.new_state,
                firing_started_at=snapshot.firing_started_at,
                failed_while_firing=snapshot.failed_while_firing,
            )
        },
        sends_messages=outcome.notification != NotificationAction.NONE,
    )


@frozen
class _Move:
    before: AlertState
    after: AlertState
    firing_started_at: datetime | None
    failed_while_firing: bool = False


def _request(
    check: PlatformAlertCheckInput,
    recorded: PlatformAlertOutcome,
    moves: dict[str, _Move],
    *,
    sends_messages: bool,
) -> AlertDeliveryRequest | None:
    """The delivery for a recorded outcome, or None when it neither announces nor moves a firing.

    A firing that opens or closes needs a delivery even when cooldown or mute held the message,
    because a paging destination needs one resolve for every trigger.
    """
    actions = {
        key: action
        for key, move in moves.items()
        if (
            action := decide_incident_action(
                move.before,
                move.after,
                policy=POLICY,
                firing_started_at=move.firing_started_at,
                failed_while_firing=move.failed_while_firing,
            )
        )
        is not None
    }
    if actions and not has_incident_destination(team_id=check.team_id, configuration_id=check.id):
        actions = {}
    if not sends_messages and not actions:
        return None
    return AlertDeliveryRequest(
        source=SOURCE,
        team_id=check.team_id,
        configuration_id=str(check.id),
        evaluation_key=recorded.evaluation_key,
        destination_alert_id=str(check.destination_alert_id),
        event_ids_by_kind=EVENT_IDS_BY_KIND,
        event_ids_by_incident_action=EVENT_IDS_BY_INCIDENT_ACTION,
        incident_actions=actions,
        sends_messages=sends_messages,
        source_alert_url=alert_url(check.team_id, check.id),
        owned_by_platform=check.owned_by_platform,
        overflowed=recorded.overflowed,
        overflow_is_lower_bound=recorded.overflow_is_lower_bound,
        parts=delivery_parts(recorded, actions),
    )


def _collect(
    decided: Sequence[Decision], *, team_id: int, slot: str, past_budget: int, behind_floor: int
) -> SourceBatchEvaluation:
    """The batch, held to one payload. A check past the query budget or the payload, or behind its
    read floor, keeps its due time."""
    outcomes: list[PlatformAlertOutcome] = []
    deliveries: list[AlertDeliveryRequest] = []
    deferred = 0
    spent = 0
    for outcome, delivery in decided:
        size = payload_bytes(outcome) + (payload_bytes(delivery) if delivery is not None else 0)
        if spent + size > MAX_BATCH_PAYLOAD_BYTES:
            deferred += 1
            continue
        spent += size
        outcomes.append(outcome)
        if delivery is not None:
            deliveries.append(delivery)
    omitted = past_budget + deferred + behind_floor
    if omitted:
        logger.warning(
            "Deferred metrics alert checks",
            team_id=team_id,
            slot=slot,
            past_budget=past_budget,
            over_payload=deferred,
            behind_floor=behind_floor,
        )
        safe_record(increment_checks_deferred, SOURCE.value, omitted)
    return SourceBatchEvaluation(outcomes=tuple(outcomes), deliveries=tuple(deliveries), omitted=omitted)
