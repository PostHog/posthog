"""The backtest of the observation windows on the history of a team.

It answers whether the windows would have found the bad rollouts before the people who made them rolled them back,
and how many alerts they would have raised for nothing.

1. Windows: every edit in the range that raised exposure opens a window, as the tick would open it.
2. Rollbacks: the first later version of the flag that no longer raises exposure over the config before the edit,
   within `rollback_within`. That is the rule that closes a window as reverted, so disabling and deleting count.
3. Labels: a rollback is a bad case when errors dropped after it, a signal that the score never reads. Either the people
   with an error of an issue first seen after the edit, or the error rate of the team. Too few errors leave the case
   doubtful, for a person to review. The answer to the rollback reason question replaces the automatic label.
4. Replay: each window advances hour by hour, and each tick reads only the buckets that ended before it. The queries
   read the whole span of each window once, because the counts since the edit of a bucket only hold events up to the
   end of that bucket. So one fetch serves every set of parameters and every way of matching the conditions.

A rollback that closes several windows, such as the one after a rollout in steps, is one case. The backtest found a
bad case when any of its windows became suspicious before the rollback. Every other suspicious window raised an alert
that the backtest counts as unnecessary, for a person to review: an error fixed forward is a real regression.

Two inputs are later than a tick would read them, so the matches by properties are a little optimistic: a relative
date in a condition counts back from the end of the range that one query reads, and a cohort holds its members of
today.
"""

import math
import itertools
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from pydantic import TypeAdapter

from posthog.hogql.errors import TransientQueryError

from posthog.dataclasses import frozen
from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.models import Team

from products.feature_flags.backend.exposure_change import (
    ExposureChange,
    ExposureChangeKind,
    ExposureDirection,
    FlagExposureConfig,
    classify_exposure_change,
)
from products.feature_flags.backend.facade.config import ConfigFormatError
from products.feature_flags.backend.flag_windows.baseline import (
    DAY,
    HOUR,
    BaselineHour,
    HourErrors,
    error_baseline,
    errors_by_hour,
)
from products.feature_flags.backend.flag_windows.errors import ErrorBucket, ErrorCounts, errors_by_bucket
from products.feature_flags.backend.flag_windows.exposure import ExposureBucket, exposure_by_bucket
from products.feature_flags.backend.flag_windows.history import FlagHistory, FlagVersion
from products.feature_flags.backend.flag_windows.last_values import LastValueBucket, last_values_by_bucket
from products.feature_flags.backend.flag_windows.opening import watched_edit
from products.feature_flags.backend.flag_windows.query import ConditionMatch, QueryLimits, WatchedEdit, query_limits
from products.feature_flags.backend.flag_windows.score import HourExcess, excess_by_hour
from products.feature_flags.backend.flag_windows.window import (
    WEB_WINDOW_PARAMETERS,
    CloseReason,
    ObservationWindow,
    WindowParameters,
    WindowState,
    advance_window,
)
from products.feature_flags.backend.rollback_reason import RollbackReason

BACKTEST_LIMITS = QueryLimits(timeout_seconds=600, max_threads=8)
# The edits that one query reads. Each edit adds columns, so a day with many edits splits into several queries.
EDITS_PER_QUERY = 10


@frozen
class BacktestParameters:
    # A version of the flag that no longer raises exposure this long after the edit is its rollback.
    rollback_within: timedelta
    # The errors of this long before the rollback are compared with the errors of this long after it.
    label_span: timedelta
    # Fewer people with errors than this before the rollback leave the case doubtful.
    min_label_errors: int
    # New errors stopped when the people with them after the rollback are at most this share of those before it.
    stopped_share: float
    # The error rate of the team dropped when it was above the same hours of earlier weeks before the rollback, and
    # that excess drops with a one-sided z of at least `drop_z`, and by at least `min_relative_drop` of the rate before
    # the rollback. The raw rate follows the time of day, and on a large team that pattern alone reaches any z.
    drop_z: float
    min_relative_drop: float
    # An hour with fewer active people than this, or without two earlier weeks that have them, has no excess.
    min_active: int
    window: WindowParameters = WEB_WINDOW_PARAMETERS

    def __post_init__(self) -> None:
        if self.rollback_within > self.window.max_duration:
            raise ValueError(
                f"A rollback after the window expires can't close it, got {self.rollback_within} for a window of "
                f"{self.window.max_duration}"
            )
        if self.label_span < HOUR:
            raise ValueError(f"The label compares whole hours, got a span of {self.label_span}")


DEFAULT_PARAMETERS = BacktestParameters(
    rollback_within=timedelta(hours=72),
    label_span=timedelta(hours=6),
    min_label_errors=10,
    stopped_share=0.25,
    drop_z=3.0,
    min_relative_drop=0.2,
    min_active=50,
)

# The ways that level 1 finds the people in the watched conditions. None compares everyone with the flag.
CONDITION_MATCHES: tuple[ConditionMatch | None, ...] = (ConditionMatch.REASON, ConditionMatch.PROPERTIES, None)


class Label(StrEnum):
    BAD = "bad"
    NOT_BAD = "not_bad"
    DOUBTFUL = "doubtful"


_LABEL_BY_REASON = {
    RollbackReason.ERRORS: Label.BAD,
    RollbackReason.METRICS: Label.NOT_BAD,
    RollbackReason.PLANNED: Label.NOT_BAD,
    RollbackReason.WRONG_CONFIGURATION: Label.NOT_BAD,
    RollbackReason.OTHER: Label.DOUBTFUL,
}


@frozen
class Rollback:
    at: datetime
    activity_log_id: str | None
    reason: RollbackReason | None


@frozen
class BacktestWindow:
    flag_id: int
    window: ObservationWindow
    kinds: frozenset[ExposureChangeKind]
    rollback: Rollback | None

    @property
    def edit(self) -> WatchedEdit:
        return self.window.edit


@frozen
class TriggerMiss:
    """A rollback that no window watches, because the edit before it didn't raise exposure as the flag stores it, for
    example a cohort edit or a payload edit."""

    flag_id: int
    at: datetime
    activity_log_id: str | None
    reason: RollbackReason | None


@frozen
class Candidates:
    windows: tuple[BacktestWindow, ...]
    misses: tuple[TriggerMiss, ...]
    unreadable: int


def find_candidates(
    histories: Iterable[FlagHistory],
    start: datetime,
    end: datetime,
    parameters: BacktestParameters,
    excluded_flag_ids: frozenset[int] = frozenset(),
) -> Candidates:
    """The windows that the edits in `[start, end)` open, and the rollbacks that no window watches. A flag in
    `excluded_flag_ids`, such as one that another product owns, opens no window."""
    windows: list[BacktestWindow] = []
    misses: list[TriggerMiss] = []
    unreadable = 0
    for history in histories:
        if history.flag_id in excluded_flag_ids:
            continue
        flag_windows: list[BacktestWindow] = []
        directions: dict[int, ExposureDirection] = {}
        for index, version in enumerate(history.versions):
            if version.since is None or not start <= version.since < end or version.config is None:
                continue
            before = _config_before(history.versions[index - 1].config if index else None, version.config)
            try:
                change = classify_exposure_change(before=before, after=version.config)
                directions[index] = change.direction
                if change.direction == ExposureDirection.RAISES:
                    flag_windows.append(_window(history, index, before, change, parameters))
                elif change.direction == ExposureDirection.LOWERS and (
                    successor := _successor(history, index, flag_windows, parameters)
                ):
                    flag_windows.append(successor)
            except ConfigFormatError:
                unreadable += 1
        windows += flag_windows
        misses += [
            TriggerMiss(
                flag_id=history.flag_id,
                at=version.since,
                activity_log_id=version.activity_log_id,
                reason=version.rollback_reason,
            )
            for index, direction in directions.items()
            if direction == ExposureDirection.LOWERS
            and (version := history.versions[index]).since is not None
            and not _watched(version.since, flag_windows, parameters)
            and _follows_edit(history, index, directions, parameters.rollback_within)
        ]
    return Candidates(windows=tuple(windows), misses=tuple(misses), unreadable=unreadable)


def _config_before(previous: FlagExposureConfig | None, after: FlagExposureConfig) -> FlagExposureConfig:
    # A flag created in the range served nobody before.
    return previous if previous is not None else replace(after, active=False)


def _window(
    history: FlagHistory, index: int, before: FlagExposureConfig, change: ExposureChange, parameters: BacktestParameters
) -> BacktestWindow:
    version = history.versions[index]
    assert version.since is not None and version.config is not None
    edit = watched_edit(
        edit_id=version.activity_log_id or f"{history.flag_id}-{version.since.isoformat()}",
        edited_at=version.since,
        before=before,
        after=version.config,
        change=change,
    )
    return BacktestWindow(
        flag_id=history.flag_id,
        window=ObservationWindow(edit=edit, config_before=before, config_after=version.config, state=WindowState.OPEN),
        kinds=change.kinds,
        rollback=_rollback(history.versions[index + 1 :], before, version.since + parameters.rollback_within),
    )


def _successor(
    history: FlagHistory, index: int, earlier: Sequence[BacktestWindow], parameters: BacktestParameters
) -> BacktestWindow | None:
    """The window that watches what is left of the latest window after an edit that lowers exposure without reverting
    it, as the tick opens it after closing that window as superseded."""
    version = history.versions[index]
    if not earlier or version.since is None or version.config is None:
        return None
    latest = earlier[-1]
    if version.since >= latest.edit.edited_at + parameters.window.max_duration:
        return None
    if latest.rollback is not None and latest.rollback.at <= version.since:
        return None
    before = latest.window.config_before
    change = classify_exposure_change(before=before, after=version.config)
    if change.direction != ExposureDirection.RAISES:
        return None
    # The rollback of the raise reverts what is left too, and the deadline of `rollback_within` counts from the raise.
    return replace(_window(history, index, before, change, parameters), rollback=latest.rollback)


def _rollback(later: Sequence[FlagVersion], before: FlagExposureConfig, until: datetime) -> Rollback | None:
    for version in later:
        if version.since is None or version.since > until or version.config is None:
            return None
        try:
            change = classify_exposure_change(before=before, after=version.config)
        except ConfigFormatError:
            return None
        if change.direction != ExposureDirection.RAISES:
            return Rollback(at=version.since, activity_log_id=version.activity_log_id, reason=version.rollback_reason)
    return None


def _watched(moment: datetime, windows: Sequence[BacktestWindow], parameters: BacktestParameters) -> bool:
    """Whether a window of the flag watched it at `moment`, so a lowering then is its rollback or its successor."""
    for window in windows:
        closes_at = window.rollback.at if window.rollback else window.edit.edited_at + parameters.window.max_duration
        if window.edit.edited_at <= moment <= closes_at:
            return True
    return False


def _follows_edit(
    history: FlagHistory, index: int, directions: Mapping[int, ExposureDirection], within: timedelta
) -> bool:
    """Whether the version before the one at `index` came at most `within` before it and didn't lower exposure, or the
    person said that errors drove it. A ramp down in steps is planned, so a lowering right after a lowering doesn't
    count."""
    version = history.versions[index]
    if version.rollback_reason == RollbackReason.ERRORS:
        return True
    if index == 0:
        return False
    previous = history.versions[index - 1]
    assert version.since is not None
    return (
        previous.since is not None
        and version.since - within <= previous.since
        and directions.get(index - 1) != ExposureDirection.LOWERS
    )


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


@frozen
class BacktestData:
    team_id: int
    windows: Mapping[str, WindowData]
    actors: tuple[ActorHours, ...]
    # The data holds nothing from this time on.
    until: datetime
    # The exposure counts hold the people of one in this many distinct ids.
    sample_one_in: int = 1
    # The edits whose own queries ran out of time, so that a rerun doesn't read them again.
    skipped: frozenset[str] = frozenset()

    def actor(self, group_type_index: int | None) -> ActorHours:
        for actor in self.actors:
            if actor.group_type_index == group_type_index:
                return actor
        return ActorHours(group_type_index=group_type_index, hours={}, baseline={}, days=frozenset())


_DATA_ADAPTER = TypeAdapter(BacktestData)


def dump_data(data: BacktestData) -> bytes:
    return _DATA_ADAPTER.dump_json(data)


def load_data(raw: bytes) -> BacktestData:
    """The data that `dump_data` wrote. It builds only the declared types, so a changed file can't run code."""
    return _DATA_ADAPTER.validate_json(raw)


def _resumed(team: Team, now: datetime, earlier: BacktestData | None, sample_one_in: int) -> BacktestData:
    if earlier is None:
        return BacktestData(team_id=team.pk, windows={}, actors=(), until=_hour(now), sample_one_in=sample_one_in)
    if earlier.team_id != team.pk:
        raise ValueError(f"The data of team {earlier.team_id} can't serve team {team.pk}")
    if earlier.sample_one_in != sample_one_in:
        raise ValueError(
            f"The data read one in {earlier.sample_one_in} distinct ids, and can't serve a run of one in {sample_one_in}"
        )
    return earlier


class _DataReader:
    """The data that `fetch_data` has read so far, and the queries that add to it."""

    def __init__(self, team: Team, windows: Sequence[BacktestWindow], earlier: BacktestData) -> None:
        self.team = team
        self.until = earlier.until
        self.sample_one_in = earlier.sample_one_in
        self.data = dict(earlier.windows)
        self.skipped = set(earlier.skipped)
        self.kinds = sorted(
            {window.edit.group_type_index for window in windows} | {actor.group_type_index for actor in earlier.actors},
            key=_kind_order,
        )
        self.hours = {kind: dict(earlier.actor(kind).hours) for kind in self.kinds}
        self.baseline = {kind: dict(earlier.actor(kind).baseline) for kind in self.kinds}
        self.days = {kind: set(earlier.actor(kind).days) for kind in self.kinds}

    def snapshot(self) -> BacktestData:
        actors = tuple(
            ActorHours(
                group_type_index=kind,
                hours=self.hours[kind],
                baseline=self.baseline[kind],
                days=frozenset(self.days[kind]),
            )
            for kind in self.kinds
        )
        return BacktestData(
            team_id=self.team.pk,
            windows=self.data,
            actors=actors,
            until=self.until,
            sample_one_in=self.sample_one_in,
            skipped=frozenset(self.skipped),
        )

    def _lacks_data(self, edit_id: str) -> bool:
        if edit_id in self.skipped:
            return False
        cached = self.data.get(edit_id)
        return cached is None or (cached.last_values is None and self.sample_one_in == 1)

    def unread_by_day(self, windows: Sequence[BacktestWindow]) -> dict[datetime, list[WatchedEdit]]:
        unread: dict[datetime, list[WatchedEdit]] = {}
        for window in windows:
            if self._lacks_data(window.edit.id):
                unread.setdefault(_day(window.edit.edited_at), []).append(window.edit)
        return unread

    def _read(self, edits: Sequence[WatchedEdit], day: datetime, end: datetime) -> None:
        exposure = exposure_by_bucket(self.team, edits, day, end, HOUR, sample_one_in=self.sample_one_in)
        errors = errors_by_bucket(self.team, edits, day, end, HOUR)
        last_values = {} if self.sample_one_in > 1 else last_values_by_bucket(self.team, edits, day, end, HOUR)
        for edit in edits:
            values = last_values.get(edit.id)
            self.data[edit.id] = WindowData(
                exposure=tuple(exposure[edit.id]),
                errors=tuple(errors[edit.id]),
                last_values=tuple(values) if values is not None else None,
            )

    def _read_chunk(self, chunk: Sequence[WatchedEdit], day: datetime, end: datetime) -> None:
        try:
            self._read(chunk, day, end)
        except (ClickHouseQueryTimeOut, TransientQueryError):
            if len(chunk) == 1:
                self.skipped.add(chunk[0].id)
                return
            # The filters or the flag calls of one edit can make the queries of its whole chunk too slow.
            for edit in chunk:
                try:
                    self._read([edit], day, end)
                except (ClickHouseQueryTimeOut, TransientQueryError):
                    self.skipped.add(edit.id)

    def _read_last_values(self, edits: Sequence[WatchedEdit], day: datetime, end: datetime) -> None:
        last_values = last_values_by_bucket(self.team, edits, day, end, HOUR)
        for edit in edits:
            values = last_values.get(edit.id)
            self.data[edit.id] = replace(self.data[edit.id], last_values=tuple(values) if values is not None else None)

    def read_edits(self, edits: Sequence[WatchedEdit], day: datetime, end: datetime) -> None:
        # The query of the counts by last value can run out of time on one run and fit on the next. A rerun reads only
        # those counts again, because the exposure and the errors of the edit are already in the data.
        without_last_values = [edit for edit in edits if edit.id in self.data]
        unread = [edit for edit in edits if edit.id not in self.data]
        for chunk in itertools.batched(unread, EDITS_PER_QUERY, strict=False):
            self._read_chunk(chunk, day, end)
        for chunk in itertools.batched(without_last_values, EDITS_PER_QUERY, strict=False):
            self._read_last_values(chunk, day, end)

    def read_actor_day(self, day: datetime, kinds: Sequence[int | None]) -> None:
        for kind, by_hour in errors_by_hour(self.team, kinds, day.date()).items():
            self.hours[kind] |= {day + hour * HOUR: counts for hour, counts in enumerate(by_hour)}
        for kind, baseline_hours in error_baseline(self.team, kinds, day.date()).items():
            self.baseline[kind] |= {hour.start: hour for hour in baseline_hours}
        for kind in kinds:
            self.days[kind].add(day)


def fetch_data(
    team: Team,
    windows: Sequence[BacktestWindow],
    parameters: BacktestParameters,
    now: datetime,
    earlier: BacktestData | None = None,
    checkpoint: Callable[[BacktestData], None] | None = None,
    sample_one_in: int = 1,
) -> BacktestData:
    """Reads what the windows need, with one set of queries per day of edits. It skips what `earlier` holds, and
    passes what it has read so far to `checkpoint` after each day, so that a failed query doesn't lose the run. When
    the queries of a chunk of edits run out of time, each edit of the chunk gets its own queries, and an edit whose own
    queries also run out of time is skipped.

    `sample_one_in` counts the exposure of only one in that many distinct ids, so that a team too large for a full
    scan fits in the time limit. A sampled run reads no counts by last value, because the flag calls can come from
    `flag_evaluations`, which can't sample the same distinct ids as the events. The score then reads the curve from the
    exposure counts."""
    reader = _DataReader(team, windows, _resumed(team, now, earlier, sample_one_in))
    span = max(parameters.window.max_duration, parameters.rollback_within + parameters.label_span) + HOUR
    unread = reader.unread_by_day(windows)
    with query_limits(BACKTEST_LIMITS):
        for day in sorted(unread):
            end = min(day + DAY + span, reader.until)
            if end <= day:
                continue
            reader.read_edits(unread[day], day, end)
            if checkpoint is not None:
                checkpoint(reader.snapshot())

        for day, missing in sorted(_missing_days(windows, reader.days, span).items()):
            if day >= reader.until:
                break
            reader.read_actor_day(day, missing)
            if checkpoint is not None:
                checkpoint(reader.snapshot())
    return reader.snapshot()


def _missing_days(
    windows: Sequence[BacktestWindow], days: Mapping[int | None, set[datetime]], span: timedelta
) -> dict[datetime, list[int | None]]:
    """The kinds of actor that lack the hours and baseline of each day that a window reads."""
    missing: dict[datetime, set[int | None]] = {}
    for window in windows:
        kind = window.edit.group_type_index
        first = _day(window.edit.edited_at)
        for offset in range(math.ceil(span / DAY) + 1):
            day = first + offset * DAY
            if day not in days[kind]:
                missing.setdefault(day, set()).add(kind)
    return {day: sorted(kinds, key=_kind_order) for day, kinds in missing.items()}


def _kind_order(kind: int | None) -> int:
    return -1 if kind is None else kind


@frozen
class Replay:
    suspicious_at: datetime | None
    close_reason: CloseReason | None
    closed_at: datetime | None
    max_score: float


def replay_window(
    window: BacktestWindow,
    history: FlagHistory,
    data: BacktestData,
    parameters: WindowParameters,
    condition_match: ConditionMatch | None,
) -> Replay:
    """Advances the window by one tick at the end of each hour, from the first hour after the edit, until it closes or
    the data ends."""
    edit = window.edit
    window_data = data.windows[edit.id]
    actor = data.actor(edit.group_type_index)
    first_hour = _hour(edit.edited_at)
    last_tick = min(edit.edited_at + parameters.max_duration + HOUR, data.until)
    hours = {start: counts for start, counts in actor.hours.items() if first_hour <= start < last_tick}
    baseline = sorted(
        (hour for start, hour in actor.baseline.items() if first_hour <= start < last_tick), key=lambda hour: hour.start
    )
    observed = window.window
    if condition_match is None and edit.conditions:
        # The score compares the people in the watched conditions only when it has a way to find them, so with no
        # restriction the window reads as one that watches the whole flag.
        observed = replace(observed, edit=replace(edit, conditions=()))
    suspicious_at: datetime | None = None
    max_score = 0.0
    tick = first_hour + HOUR
    while tick <= last_tick:
        flag = history.config_at(tick)
        if flag is None:
            raise ValueError(f"The flag of edit {edit.id} has no config at {tick}")
        outcome = advance_window(
            observed,
            flag=flag,
            now=tick,
            exposure=_before(window_data.exposure, tick),
            errors_since_edit=_errors_since_edit(window_data.errors, tick),
            hours={start: counts for start, counts in hours.items() if start + HOUR <= tick},
            baseline=[hour for hour in baseline if hour.start + HOUR <= tick],
            last_values=_before(window_data.last_values, tick) if window_data.last_values is not None else None,
            parameters=parameters,
            condition_match=condition_match,
        )
        if outcome.score is not None:
            max_score = max(max_score, outcome.score.score)
        if outcome.state == WindowState.SUSPICIOUS and suspicious_at is None:
            suspicious_at = tick
        if outcome.state == WindowState.CLOSED:
            return Replay(
                suspicious_at=suspicious_at, close_reason=outcome.close_reason, closed_at=tick, max_score=max_score
            )
        observed = replace(observed, state=outcome.state)
        tick += HOUR
    return Replay(suspicious_at=suspicious_at, close_reason=None, closed_at=None, max_score=max_score)


class _Bucket(Protocol):
    @property
    def start(self) -> datetime: ...


def _before[B: _Bucket](buckets: Sequence[B], tick: datetime) -> list[B]:
    return [bucket for bucket in buckets if bucket.start + HOUR <= tick]


def _errors_since_edit(errors: Sequence[ErrorBucket], tick: datetime) -> ErrorCounts:
    complete = _before(errors, tick)
    return complete[-1].since_edit if complete else ErrorCounts(with_errors=0, with_new_errors=0, by_variant={})


@frozen
class LabelEvidence:
    # The hours on each side of the rollback. Both sides hold as many, so their sums compare.
    hours: int
    # People with an error of an issue first seen after the edit, summed over the hours of each side.
    new_errors_before: int
    new_errors_after: int
    # The share of the active people of the team with an error, per hour, on each side.
    rate_before: float
    rate_after: float
    # The mean rate of the hours of each side minus the mean rate of the same hours in earlier weeks. Zero when a side
    # has no hour with an excess.
    excess_before: float
    excess_after: float
    drop_z: float


def label_window(
    window: BacktestWindow, data: BacktestData, parameters: BacktestParameters
) -> tuple[Label, LabelEvidence] | None:
    """The label of the rollback of the window, or None when it has none or the data ends before the label span.
    The hour of the rollback holds both sides, so it is left out. A rollback in the hour of the edit leaves no hour
    before it, so only a rollback reason can label it."""
    rollback = window.rollback
    if rollback is None:
        return None
    rollback_hour = _hour(rollback.at)
    span = min(parameters.label_span, rollback_hour - _hour(window.edit.edited_at))
    after_start = rollback_hour + HOUR
    if after_start + parameters.label_span > data.until:
        return None
    before_start, after_end = rollback_hour - span, after_start + span

    errors = data.windows[window.edit.id].errors
    new_before = sum(b.in_bucket.with_new_errors for b in errors if before_start <= b.start < rollback_hour)
    new_after = sum(b.in_bucket.with_new_errors for b in errors if after_start <= b.start < after_end)
    actor = data.actor(window.edit.group_type_index)
    before = {start: counts for start, counts in actor.hours.items() if before_start <= start < rollback_hour}
    after = {start: counts for start, counts in actor.hours.items() if after_start <= start < after_end}
    baseline = [hour for start, hour in actor.baseline.items() if before_start <= start < after_end]
    excess = excess_by_hour(window.edit, {**before, **after}, baseline, parameters.min_active)
    evidence = _evidence(int(span / HOUR), new_before, new_after, before, after, excess)
    if rollback.reason is not None:
        return _LABEL_BY_REASON[rollback.reason], evidence
    new_errors_stopped = (
        new_before >= parameters.min_label_errors and new_after <= parameters.stopped_share * new_before
    )
    rate_dropped = (
        evidence.drop_z >= parameters.drop_z
        and evidence.excess_before > 0
        and evidence.excess_before - evidence.excess_after >= parameters.min_relative_drop * evidence.rate_before
    )
    if new_errors_stopped or rate_dropped:
        return Label.BAD, evidence
    errors_before = sum(counts.with_errors for counts in before.values())
    if errors_before < parameters.min_label_errors and new_before < parameters.min_label_errors:
        return Label.DOUBTFUL, evidence
    return Label.NOT_BAD, evidence


def _evidence(
    hours: int,
    new_before: int,
    new_after: int,
    before: Mapping[datetime, HourErrors],
    after: Mapping[datetime, HourErrors],
    excess: Mapping[datetime, HourExcess],
) -> LabelEvidence:
    """The evidence with the error rates of both sides, and the z of the drop of their excess."""
    evidence = LabelEvidence(
        hours=hours,
        new_errors_before=new_before,
        new_errors_after=new_after,
        rate_before=_rate(before.values()),
        rate_after=_rate(after.values()),
        excess_before=0.0,
        excess_after=0.0,
        drop_z=0.0,
    )
    excess_before = [excess[start] for start in before if start in excess]
    excess_after = [excess[start] for start in after if start in excess]
    if not excess_before or not excess_after:
        return evidence
    mean_before = statistics.fmean(hour.rate for hour in excess_before)
    mean_after = statistics.fmean(hour.rate for hour in excess_after)
    variance = _variance_of_mean(excess_before) + _variance_of_mean(excess_after)
    return replace(
        evidence,
        excess_before=mean_before,
        excess_after=mean_after,
        drop_z=(mean_before - mean_after) / math.sqrt(variance) if variance > 0 else 0.0,
    )


def _rate(hours: Iterable[HourErrors]) -> float:
    counts = list(hours)
    active = sum(hour.active for hour in counts)
    return sum(hour.with_errors for hour in counts) / active if active else 0.0


def _variance_of_mean(excess: Sequence[HourExcess]) -> float:
    return sum(hour.spread**2 for hour in excess) / len(excess) ** 2


@frozen
class WindowResult:
    window: BacktestWindow
    label: Label | None
    evidence: LabelEvidence | None
    replays: Mapping[str, Replay]


def run_backtest(
    candidates: Candidates,
    histories: Mapping[int, FlagHistory],
    data: BacktestData,
    parameters: BacktestParameters,
) -> list[WindowResult]:
    results = []
    for window in candidates.windows:
        if window.edit.id not in data.windows:
            continue
        labeled = label_window(window, data, parameters)
        matches = CONDITION_MATCHES if window.edit.conditions else (None,)
        results.append(
            WindowResult(
                window=window,
                label=labeled[0] if labeled else None,
                evidence=labeled[1] if labeled else None,
                replays={
                    _match_name(match): replay_window(window, histories[window.flag_id], data, parameters.window, match)
                    for match in matches
                },
            )
        )
    return results


@frozen
class _Case:
    """The windows that one rollback closes, or one window without a rollback. A rollout in steps opens a window per
    step, and the rollback after the last step reverts them all, so it is one case."""

    results: tuple[WindowResult, ...]

    @property
    def rollback(self) -> Rollback | None:
        return self.results[0].window.rollback

    @property
    def label(self) -> Label | None:
        labels = {result.label for result in self.results}
        return next((label for label in (Label.BAD, Label.DOUBTFUL, Label.NOT_BAD) if label in labels), None)

    def first_alert(self, match: str) -> tuple[datetime, WindowResult] | None:
        """The earliest alert of the case, and the window that raised it."""
        alerts = [
            (replay.suspicious_at, result)
            for result in self.results
            if (replay := result.replays.get(match) or result.replays[_match_name(None)]).suspicious_at is not None
        ]
        return min(alerts, key=lambda alert: alert[0], default=None)


def summarize(
    results: Sequence[WindowResult], candidates: Candidates, start: datetime, end: datetime
) -> dict[str, Any]:
    """The bad cases found and missed, the alerts that weren't needed per week and the lead times, for each condition
    match. A window without watched conditions counts the same under each match."""
    weeks = max((end - start) / timedelta(weeks=1), 1 / 7)
    grouped: dict[str, list[WindowResult]] = {}
    for result in results:
        rollback = result.window.rollback
        key = f"rollback:{rollback.activity_log_id or rollback.at.isoformat()}" if rollback else result.window.edit.id
        grouped.setdefault(f"{result.window.flag_id}:{key}", []).append(result)
    cases = [_Case(results=tuple(group)) for group in grouped.values()]
    bad = [case for case in cases if case.label == Label.BAD]

    by_match: dict[str, dict[str, Any]] = {}
    for name in (_match_name(match) for match in CONDITION_MATCHES):
        lead_times: list[float] = []
        unnecessary: list[str] = []
        doubtful: list[_Case] = []
        unlabeled: list[_Case] = []
        for case in cases:
            alert = case.first_alert(name)
            if alert is None:
                continue
            alerted_at, alerted = alert
            rollback = case.rollback
            if case.label == Label.BAD:
                if rollback is not None and alerted_at < rollback.at:
                    lead_times.append((rollback.at - alerted_at) / HOUR)
            elif case.label == Label.DOUBTFUL:
                doubtful.append(case)
            elif rollback is not None and case.label is None:
                unlabeled.append(case)
            else:
                unnecessary.append(alerted.window.edit.id)
        by_match[name] = {
            "bad_cases_found": len(lead_times),
            "bad_cases_missed": len(bad) - len(lead_times),
            "found_share": len(lead_times) / len(bad) if bad else None,
            "unnecessary_alerts": len(unnecessary),
            "unnecessary_alerts_per_week": len(unnecessary) / weeks,
            "alerts_on_doubtful_cases": len(doubtful),
            "alerts_on_unlabeled_rollbacks": len(unlabeled),
            "lead_time_hours_median": statistics.median(lead_times) if lead_times else None,
            "lead_time_hours": sorted(lead_times),
            "alerts_to_review": unnecessary,
        }
    return {
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "windows": len(candidates.windows),
        "windows_replayed": len(results),
        "unreadable_edits": candidates.unreadable,
        "rollbacks": sum(1 for case in cases if case.rollback is not None),
        "labels": {label.value: sum(1 for case in cases if case.label == label) for label in Label},
        "doubtful_to_review": [case.results[0].window.edit.id for case in cases if case.label == Label.DOUBTFUL],
        "trigger_misses": len(candidates.misses),
        "trigger_misses_answered_errors": sum(1 for miss in candidates.misses if miss.reason == RollbackReason.ERRORS),
        "by_condition_match": by_match,
    }


def _match_name(match: ConditionMatch | None) -> str:
    return match.value if match is not None else "none"


def _hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _day(moment: datetime) -> datetime:
    return _hour(moment).replace(hour=0)
