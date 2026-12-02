"""Time bucketing shared by the windowed trend series, so they agree on grain and bucket alignment."""

from datetime import UTC, date, datetime, timedelta
from typing import Literal

from posthog.dataclasses import frozen
from posthog.interval_specs import interval_spec
from posthog.week_start_day import WeekStartDay

Granularity = Literal["hour", "day", "week"]


def pick_granularity(date_from: datetime, date_to: datetime | None) -> Granularity:
    end = date_to or datetime.now(tz=date_from.tzinfo)
    span = end - date_from
    if span <= timedelta(hours=48):
        return "hour"
    if span <= timedelta(days=90):
        return "day"
    return "week"


@frozen
class Bucketing:
    """The window cut into buckets on the boundaries of ``date_from``'s timezone, which is the team
    timezone that HogQL truncates ``bucket_expr`` in. A bucket is keyed by its start as a UTC instant."""

    date_from: datetime
    date_to: datetime | None
    granularity: Granularity

    def bucket_expr(self, column: str) -> str:
        """ClickHouse truncation expression for ``column``. A week starts on Monday."""
        if self.granularity == "hour":
            return f"toStartOfHour({column})"
        if self.granularity == "day":
            return f"toStartOfDay({column})"
        return f"toStartOfWeek({column}, 1)"

    def start_of(self, value: datetime | date) -> datetime:
        """The start of the bucket that holds ``value``. A naive ``value`` or a ``date`` is wall-clock
        time in the window's timezone. ClickHouse returns a ``date`` for a week bucket."""
        zone = self.date_from.tzinfo or UTC
        if not isinstance(value, datetime):
            local = datetime(value.year, value.month, value.day, tzinfo=zone)
        elif value.tzinfo is None:
            local = value.replace(tzinfo=zone)
        else:
            local = value.astimezone(zone)
        return interval_spec(self.granularity).align(local, WeekStartDay.MONDAY).astimezone(UTC)

    def starts(self) -> list[datetime]:
        """Every bucket start across the window, oldest first."""
        end = self.start_of(self.date_to or datetime.now(tz=UTC))
        # A DST change makes a local day or week an hour shorter or longer than its step. Half a step
        # of overshoot lands inside the next bucket either way, and truncation finds its start.
        period = interval_spec(self.granularity).period
        overshoot = period * 1.5
        starts: list[datetime] = []
        current = self.start_of(self.date_from)
        while current <= end:
            starts.append(current)
            following = self.start_of(current + overshoot)
            # A zone that sets its clock back most of a day repeats a local date, and truncation then
            # returns the bucket it started from. Stepping one period keeps the loop finite.
            current = following if following > current else current + period
        return starts
