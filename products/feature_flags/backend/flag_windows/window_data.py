"""The data that the tick of a window reads from ClickHouse, and the tick of a window on that data.

The backtest replays each window on the data of its whole span, and the scheduled scoring reads the data of the open
windows up to the latest complete hour. Both advance a window with `advance_with_data`, so that a window ticks the same
way in both. The counts by last value depend on the range start, so both read the counts of a window from the UTC
midnight before its edit.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Protocol

from posthog.dataclasses import frozen
from posthog.models import Team

from products.feature_flags.backend.exposure_change import FlagExposureConfig
from products.feature_flags.backend.flag_windows.baseline import HOUR, BaselineHour, HourErrors
from products.feature_flags.backend.flag_windows.errors import ErrorBucket, ErrorCounts, errors_by_bucket
from products.feature_flags.backend.flag_windows.exposure import ExposureBucket, exposure_by_bucket
from products.feature_flags.backend.flag_windows.last_values import LastValueBucket, last_values_by_bucket
from products.feature_flags.backend.flag_windows.query import ConditionMatch, WatchedEdit
from products.feature_flags.backend.flag_windows.window import (
    ObservationWindow,
    TickOutcome,
    WindowParameters,
    advance_window,
)

# The edits that one query reads. Each edit adds columns, so a day with many edits splits into several queries.
EDITS_PER_QUERY = 10
# `read_window_data` runs at most this many queries, one after the other.
QUERIES_PER_READ = 3


@frozen
class WindowData:
    exposure: tuple[ExposureBucket, ...]
    errors: tuple[ErrorBucket, ...]
    # None when the query of the counts by last value ran out of time or memory.
    last_values: tuple[LastValueBucket, ...] | None


@frozen
class ActorHours:
    """The errors of the team for one kind of actor, by the start of each UTC hour."""

    # None for persons, or the group type index.
    group_type_index: int | None
    hours: Mapping[datetime, HourErrors]
    baseline: Mapping[datetime, BaselineHour]
    # The UTC days whose hours and baseline this holds.
    days: frozenset[datetime]


def no_hours(group_type_index: int | None) -> ActorHours:
    return ActorHours(group_type_index=group_type_index, hours={}, baseline={}, days=frozenset())


def kind_order(group_type_index: int | None) -> int:
    return -1 if group_type_index is None else group_type_index


def start_of_hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def start_of_day(moment: datetime) -> datetime:
    return start_of_hour(moment).replace(hour=0)


def read_window_data(
    team: Team, edits: Sequence[WatchedEdit], start: datetime, end: datetime, sample_one_in: int = 1
) -> dict[str, WindowData]:
    """The hourly counts of each edit in `[start, end)`, by edit id. A sampled read has no counts by last value, because
    the flag calls can come from `flag_evaluations`, which can't sample the same distinct ids as the events."""
    exposure = exposure_by_bucket(team, edits, start, end, HOUR, sample_one_in=sample_one_in)
    errors = errors_by_bucket(team, edits, start, end, HOUR)
    last_values = {} if sample_one_in > 1 else last_values_by_bucket(team, edits, start, end, HOUR)
    data = {}
    for edit in edits:
        values = last_values.get(edit.id)
        data[edit.id] = WindowData(
            exposure=tuple(exposure[edit.id]),
            errors=tuple(errors[edit.id]),
            last_values=tuple(values) if values is not None else None,
        )
    return data


def advance_with_data(
    window: ObservationWindow,
    *,
    flag: FlagExposureConfig,
    now: datetime,
    data: WindowData,
    actor: ActorHours,
    parameters: WindowParameters,
    condition_match: ConditionMatch | None,
) -> TickOutcome:
    """Advances the window by the tick at `now`, which reads only the buckets and hours that ended at or before it."""
    edit = window.edit
    first_hour = start_of_hour(edit.edited_at)
    if condition_match is None and edit.conditions:
        # The score compares the people in the watched conditions only when it has a way to find them, so with no
        # restriction the window reads as one that watches the whole flag.
        window = replace(window, edit=replace(edit, conditions=()))
    return advance_window(
        window,
        flag=flag,
        now=now,
        exposure=_before(data.exposure, now),
        errors_since_edit=_errors_since_edit(data.errors, now),
        hours={start: counts for start, counts in actor.hours.items() if first_hour <= start and start + HOUR <= now},
        baseline=sorted(
            (hour for start, hour in actor.baseline.items() if first_hour <= start and start + HOUR <= now),
            key=lambda hour: hour.start,
        ),
        last_values=_before(data.last_values, now) if data.last_values is not None else None,
        parameters=parameters,
        condition_match=condition_match,
    )


class _Bucket(Protocol):
    @property
    def start(self) -> datetime: ...


def _before[B: _Bucket](buckets: Sequence[B], tick: datetime) -> list[B]:
    return [bucket for bucket in buckets if bucket.start + HOUR <= tick]


def _errors_since_edit(errors: Sequence[ErrorBucket], tick: datetime) -> ErrorCounts:
    complete = _before(errors, tick)
    return complete[-1].since_edit if complete else ErrorCounts(with_errors=0, with_new_errors=0, by_variant={})
