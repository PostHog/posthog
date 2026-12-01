"""Time bucketing shared by the windowed trend series, so they agree on grain and bucket alignment."""

from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Literal

Granularity = Literal["hour", "day", "week"]

_BUCKET_STEP: dict[Granularity, timedelta] = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
}


def bucket_expr(granularity: Granularity, column: str = "run_started_at") -> str:
    """ClickHouse truncation expression for ``column``. A week starts on Monday."""
    if granularity == "hour":
        return f"toStartOfHour({column})"
    if granularity == "day":
        return f"toStartOfDay({column})"
    return f"toStartOfWeek({column}, 1)"


def pick_granularity(date_from: datetime, date_to: datetime | None) -> Granularity:
    end = date_to or datetime.now(tz=date_from.tzinfo)
    span = end - date_from
    if span <= timedelta(hours=48):
        return "hour"
    if span <= timedelta(days=90):
        return "day"
    return "week"


def window_buckets(date_from: datetime, date_to: datetime | None, granularity: Granularity) -> list[datetime]:
    """Every bucket start across the window, oldest first. Boundaries fall in ``date_from``'s
    timezone, and each start is keyed like ``normalize_bucket``."""
    tz = date_from.tzinfo
    end = date_to or datetime.now(tz=tz)
    start = normalize_bucket(date_from, granularity, tz)
    end_aligned = normalize_bucket(end, granularity, tz)
    # A DST change makes a local hour or day shorter or longer than its step. Half a step of
    # overshoot lands inside the next bucket either way, and truncation finds its start.
    overshoot = _BUCKET_STEP[granularity] * 1.5
    buckets: list[datetime] = []
    current = start
    while current <= end_aligned:
        buckets.append(current)
        current = normalize_bucket(current + overshoot, granularity, tz)
    return buckets


def normalize_bucket(value: datetime | date, granularity: Granularity, tz: tzinfo | None) -> datetime:
    """The start of the bucket that holds ``value``, truncated in ``tz`` and returned in UTC, so
    query rows and ``window_buckets`` key alike and serialize as the true instant.

    A naive ``value`` or a ``date`` is wall-clock time in ``tz``. ClickHouse returns a ``date``
    for a week bucket.
    """
    zone = tz or UTC
    if not isinstance(value, datetime):
        local = datetime(value.year, value.month, value.day, tzinfo=zone)
    elif value.tzinfo is None:
        local = value.replace(tzinfo=zone)
    else:
        local = value.astimezone(zone)
    if granularity == "hour":
        return local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if granularity == "week":
        midnight -= timedelta(days=midnight.weekday())
    return midnight.astimezone(UTC)
