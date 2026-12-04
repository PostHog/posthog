"""The score of the open observation windows of one team, once per hour.

The tick of the life cycle (`flag_windows/tick.py`) opens and closes windows by the config of the flag. The score reads
the counts of each open window from ClickHouse up to the latest complete hour, and stores what the state machine of
`flag_windows/window.py` decides: the window stays open with its score, becomes suspicious, or closes because the edit
reached nobody or brought no regression.

- Each window reads its counts again from the UTC midnight before its edit, so one query reads at most a day plus the
  maximum duration of a window. The counts since the edit can't come from the counts of earlier hours, because a person
  can be in many hours.
- The errors of the team by hour and their baseline don't change once a day is complete, so the cursor of the team
  keeps them, and each tick reads only the days that it lacks and the current day.
- A query that runs out of time or memory leaves its windows without a score for the hour. They try again on the next
  tick, and expire like any other window when they never fit.
- The score starts no query after its budget, and the windows that it didn't read wait for the next tick. A thread
  keeps running after its activity times out, so without a budget a slow score would overlap the next one.
- The life cycle closes the windows by the config of the flag, because it opens the successor of a superseded window.
  The score leaves those closes to it.
"""

import itertools
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from time import monotonic
from typing import Any

from django.db import transaction
from django.db.models import Q

import structlog
from pydantic import TypeAdapter

from posthog.dataclasses import frozen
from posthog.exceptions import (
    ClickHouseEstimatedQueryExecutionTimeTooLong,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.models import Team

from products.feature_flags.backend.exposure_change import FlagExposureConfig
from products.feature_flags.backend.facade.config import ConfigFormatError
from products.feature_flags.backend.flag_windows.baseline import (
    DAY,
    HOUR,
    BaselineHour,
    HourErrors,
    error_baseline,
    errors_by_hour,
)
from products.feature_flags.backend.flag_windows.query import ConditionMatch, QueryLimits, WatchedEdit, query_limits
from products.feature_flags.backend.flag_windows.tick import current_configs, stored_window
from products.feature_flags.backend.flag_windows.window import (
    WEB_WINDOW_PARAMETERS,
    CloseReason,
    ObservationWindow,
    TickOutcome,
    WindowState,
)
from products.feature_flags.backend.flag_windows.window_data import (
    EDITS_PER_QUERY,
    ActorHours,
    WindowData,
    advance_with_data,
    read_window_data,
    start_of_day,
    start_of_hour,
)
from products.feature_flags.backend.models.observation_window import (
    FlagObservationWindow,
    FlagWindowsCursor,
    FlagWindowState,
)

logger = structlog.get_logger(__name__)

# Placeholder until the backtest compares the ways to find the people in the watched conditions.
CONDITION_MATCH: ConditionMatch | None = ConditionMatch.REASON
# A query reads every event of the team for up to 8 days. Nobody waits for it, so it gets time but few threads.
SCORE_LIMITS = QueryLimits(timeout_seconds=300, max_threads=2)
# Events arrive minutes after they happen, so an hour counts as complete only this long after it ends.
SETTLE = timedelta(minutes=15)
# The activity of the score times out one query timeout after this, so a query started before it can still end.
SCORE_BUDGET = timedelta(minutes=20)

_QUERY_FAILURES = (
    ClickHouseQueryTimeOut,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseEstimatedQueryExecutionTimeTooLong,
)
_SCORE_CLOSES = frozenset({CloseReason.NO_REACH, CloseReason.NO_REGRESSION})
_HOURS_ADAPTER = TypeAdapter(tuple[ActorHours, ...])


@frozen
class TeamScore:
    scored: int
    suspicious: int
    closed: int
    failed: int


def score_team(team_id: int, now: datetime) -> TeamScore:
    """Scores each open window of the team that has a complete hour it hasn't scored yet."""
    until = start_of_hour(now - SETTLE)
    open_rows = list(FlagObservationWindow.objects.for_team(team_id).filter(state=FlagWindowState.OPEN))
    rows = [
        row
        for row in open_rows
        if start_of_hour(row.edited_at) + HOUR <= until and (row.scored_until is None or row.scored_until < until)
    ]
    if not rows:
        return TeamScore(scored=0, suspicious=0, closed=0, failed=0)

    team = Team.objects.get(pk=team_id)
    cursor = FlagWindowsCursor.objects.for_team(team_id).get()
    windows = {str(row.activity_log_id): stored_window(row) for row in rows}
    edits = [window.edit for window in windows.values()]
    deadline = monotonic() + SCORE_BUDGET.total_seconds()
    with query_limits(SCORE_LIMITS):
        # The complete days of the error hours stay in the cursor, so reading them first makes progress on every tick
        # even when the counts don't fit in the budget.
        actors, failed_kinds = _read_error_hours(team, edits, _load_hours(cursor.error_hours), until, deadline)
        data = _read_data(team, edits, until, deadline)

    flags = current_configs(team_id, {row.feature_flag_id for row in rows})
    outcomes: dict[str, TickOutcome] = {}
    failed = 0
    for row in rows:
        key = str(row.activity_log_id)
        kind = windows[key].edit.group_type_index
        flag = flags.get(row.feature_flag_id)
        # A read of the counts by last value that runs out of time gives None. Without those counts the score misses the
        # calls of a flag that only a backend evaluates, so the window waits for the next tick instead.
        if key not in data or data[key].last_values is None or kind in failed_kinds:
            failed += 1
            continue
        if flag is None:
            continue
        first_tick = (row.scored_until or start_of_hour(row.edited_at)) + HOUR
        outcome = _advance(windows[key], flag, first_tick, until, data[key], actors[kind])
        if outcome is not None:
            outcomes[key] = outcome

    with transaction.atomic():
        for row in rows:
            if (outcome := outcomes.get(str(row.activity_log_id))) is not None:
                _store(row, outcome, until, now)
        oldest = min(start_of_hour(row.edited_at) for row in open_rows)
        cursor.error_hours = _dump_hours(_prune(actors.values(), oldest))
        cursor.save(update_fields=["error_hours"])
    return TeamScore(
        scored=len(outcomes),
        suspicious=sum(1 for outcome in outcomes.values() if outcome.state == WindowState.SUSPICIOUS),
        closed=sum(1 for outcome in outcomes.values() if outcome.state == WindowState.CLOSED),
        failed=failed,
    )


def _advance(
    window: ObservationWindow,
    flag: FlagExposureConfig,
    first_tick: datetime,
    until: datetime,
    data: WindowData,
    actor: ActorHours,
) -> TickOutcome | None:
    """Ticks the window at the end of each hour from `first_tick` to `until`, as the backtest replays it, and gives the
    outcome of the first tick that doesn't leave the window open, or of the tick at `until`. A failed read or a skipped
    run can leave several hours unscored, and the evidence of an hour can weaken in the later hours."""
    outcome: TickOutcome | None = None
    tick = first_tick
    while tick <= until:
        try:
            outcome = advance_with_data(
                window,
                flag=flag,
                now=tick,
                data=data,
                actor=actor,
                parameters=WEB_WINDOW_PARAMETERS,
                condition_match=CONDITION_MATCH,
            )
        except ConfigFormatError:
            return None
        if outcome.state != WindowState.OPEN:
            break
        tick += HOUR
    if outcome is None or (outcome.state == WindowState.CLOSED and outcome.close_reason not in _SCORE_CLOSES):
        return None
    return outcome


def _store(row: FlagObservationWindow, outcome: TickOutcome, until: datetime, now: datetime) -> None:
    fields: dict[str, Any] = {"scored_until": until}
    if outcome.score is not None:
        fields["score"] = outcome.score.score
    if outcome.state == WindowState.SUSPICIOUS:
        fields |= {"state": FlagWindowState.SUSPICIOUS, "suspicious_at": now}
    elif outcome.state == WindowState.CLOSED:
        fields |= {"state": FlagWindowState.CLOSED, "close_reason": outcome.close_reason, "closed_at": now}
    # The row was read before the ClickHouse queries. A score that outlives its activity timeout keeps running in its
    # thread, so the next life cycle tick can close the window first, and the next score can store a later hour. The
    # filters keep that close and that later score.
    FlagObservationWindow.objects.for_team(row.team_id).filter(
        Q(scored_until__isnull=True) | Q(scored_until__lt=until), pk=row.pk, state=FlagWindowState.OPEN
    ).update(**fields)


def _read_data(team: Team, edits: Sequence[WatchedEdit], until: datetime, deadline: float) -> dict[str, WindowData]:
    by_day: dict[datetime, list[WatchedEdit]] = {}
    for edit in edits:
        by_day.setdefault(start_of_day(edit.edited_at), []).append(edit)
    data: dict[str, WindowData] = {}
    for day, day_edits in sorted(by_day.items()):
        for chunk in itertools.batched(day_edits, EDITS_PER_QUERY, strict=False):
            data |= _read_chunk(team, chunk, day, until, deadline)
    return data


def _read_chunk(
    team: Team, chunk: Sequence[WatchedEdit], day: datetime, until: datetime, deadline: float
) -> dict[str, WindowData]:
    if monotonic() >= deadline:
        return {}
    try:
        return read_window_data(team, chunk, day, until)
    except _QUERY_FAILURES as error:
        logger.warning(
            "flag_windows.score_counts_failed", team_id=team.pk, windows=len(chunk), error_type=type(error).__name__
        )
    if len(chunk) == 1:
        return {}
    # The filters or the flag calls of one edit can make the queries of its whole chunk too slow, so each edit of the
    # chunk gets its own queries, and only the slow edit waits for the next tick.
    data: dict[str, WindowData] = {}
    for edit in chunk:
        data |= _read_chunk(team, [edit], day, until, deadline)
    return data


def _read_error_hours(
    team: Team,
    edits: Sequence[WatchedEdit],
    stored: Mapping[int | None, ActorHours],
    until: datetime,
    deadline: float,
) -> tuple[dict[int | None, ActorHours], set[int | None]]:
    """The errors of each kind of actor of `edits` by hour, with the days that `stored` lacks read from ClickHouse, and
    the kinds whose read failed."""
    kinds = {edit.group_type_index for edit in edits} | set(stored)
    known = {kind: stored.get(kind) or _no_hours(kind) for kind in kinds}
    hours = {kind: dict(actor.hours) for kind, actor in known.items()}
    baseline = {kind: dict(actor.baseline) for kind, actor in known.items()}
    days = {kind: set(actor.days) for kind, actor in known.items()}
    failed: set[int | None] = set()
    for day, day_kinds in sorted(_missing_days(edits, known, until).items()):
        ordered = sorted(day_kinds - failed, key=_kind_order)
        if not ordered:
            continue
        if monotonic() >= deadline:
            failed |= set(ordered)
            continue
        try:
            _read_day(team, day, ordered, until, hours=hours, baseline=baseline)
        except _QUERY_FAILURES as error:
            logger.warning("flag_windows.score_error_hours_failed", team_id=team.pk, error_type=type(error).__name__)
            failed |= set(ordered)
            continue
        if day + DAY <= until:
            for kind in ordered:
                days[kind].add(day)
    actors = {
        kind: ActorHours(group_type_index=kind, hours=hours[kind], baseline=baseline[kind], days=frozenset(days[kind]))
        for kind in kinds
    }
    return actors, failed


def _no_hours(kind: int | None) -> ActorHours:
    return ActorHours(group_type_index=kind, hours={}, baseline={}, days=frozenset())


def _kind_order(kind: int | None) -> int:
    return -1 if kind is None else kind


def _missing_days(
    edits: Sequence[WatchedEdit], known: Mapping[int | None, ActorHours], until: datetime
) -> dict[datetime, set[int | None]]:
    """The kinds of actor that lack each UTC day from the edit day of each edit up to `until`."""
    missing: dict[datetime, set[int | None]] = {}
    for edit in edits:
        kind = edit.group_type_index
        day = start_of_day(edit.edited_at)
        while day < until:
            if day not in known[kind].days:
                missing.setdefault(day, set()).add(kind)
            day += DAY
    return missing


def _read_day(
    team: Team,
    day: datetime,
    kinds: Sequence[int | None],
    until: datetime,
    *,
    hours: dict[int | None, dict[datetime, HourErrors]],
    baseline: dict[int | None, dict[datetime, BaselineHour]],
) -> None:
    """Adds the complete hours of `day` to `hours`, and its baseline to `baseline` for the kinds that lack it."""
    without_baseline = [kind for kind in kinds if day not in baseline[kind]]
    if without_baseline:
        for kind, baseline_hours in error_baseline(team, without_baseline, day.date()).items():
            baseline[kind] |= {hour.start: hour for hour in baseline_hours}
    for kind, by_hour in errors_by_hour(team, kinds, day.date()).items():
        hours[kind] |= _complete_hours(day, by_hour, until)


def _complete_hours(day: datetime, by_hour: Sequence[HourErrors], until: datetime) -> dict[datetime, HourErrors]:
    return {day + hour * HOUR: counts for hour, counts in enumerate(by_hour) if day + (hour + 1) * HOUR <= until}


def _prune(actors: Iterable[ActorHours], oldest: datetime) -> list[ActorHours]:
    """The hours from `oldest` on, which the open windows still read."""
    first_day = start_of_day(oldest)
    return [
        ActorHours(
            group_type_index=actor.group_type_index,
            hours={start: hours for start, hours in actor.hours.items() if start >= first_day},
            baseline={start: hour for start, hour in actor.baseline.items() if start >= first_day},
            days=frozenset(day for day in actor.days if day >= first_day),
        )
        for actor in actors
    ]


def _load_hours(raw: Any) -> dict[int | None, ActorHours]:
    if not raw:
        return {}
    return {actor.group_type_index: actor for actor in _HOURS_ADAPTER.validate_python(raw)}


def _dump_hours(actors: Sequence[ActorHours]) -> list[Any]:
    return _HOURS_ADAPTER.dump_python(tuple(actors), mode="json")
