"""The "For you today" highlight source contract: what a product declares, and what its sources return."""

from collections.abc import Callable
from dataclasses import field
from datetime import date
from typing import TYPE_CHECKING, Protocol, TypeVar

from pydantic.dataclasses import dataclass

from posthog.dataclasses import frozen

from .enums import HighlightInterval, HighlightLabel, HighlightMetricReason, HighlightUnit

if TYPE_CHECKING:
    from posthog.models import Team, User


class DailyValue(Protocol): ...


T = TypeVar("T", bound=DailyValue)


@dataclass(frozen=True)
class HighlightValueFormat:
    format: str | None
    prefix: str | None
    postfix: str | None
    decimal_places: int | None


@dataclass(frozen=True)
class HighlightMover:
    label: str
    value: float
    change_pct: float | None


@dataclass(frozen=True)
class HighlightExperimentResult:
    metric_name: str
    variant: str
    control: str
    variants: int
    significant: bool
    favorable: bool
    exposures: int


@dataclass(frozen=True)
class HighlightMetric:
    key: str
    name: str
    value: float
    unit: HighlightUnit
    change_pct: float | None
    series: list[float]
    interval: HighlightInterval = HighlightInterval.DAY
    url: str | None = None
    value_format: HighlightValueFormat | None = None
    period_starts: list[date] = field(default_factory=list)
    reason: HighlightMetricReason | None = None
    dashboard_name: str | None = None
    dashboard_id: int | None = None
    opened_days: int | None = None
    last_opened: date | None = None
    movers: list[HighlightMover] = field(default_factory=list)
    previous_value: float | None = None
    experiment: HighlightExperimentResult | None = None


class DailyValueNotReady(Exception):
    """A source raises this when a value it needs is still being computed. Today retries the source soon."""


@frozen
class HighlightCandidate:
    """One fact a source offers to "For you today". Today ranks every candidate and shows the best few."""

    key: str
    label: HighlightLabel
    # Today shows at most two items of one family, so a product cannot fill the list alone.
    family: str
    importance: float
    relevance: float
    title: str
    detail: str
    url: str | None = None
    series: list[float] | None = None
    # Items of different families that share a ref are about the same object, so Today shows one of them.
    ref: str | None = None
    # Today sets this to the name of the source that found the item.
    source: str = ""


@frozen
class HighlightFindings:
    items: tuple[HighlightCandidate, ...] = ()
    pulse: tuple[HighlightMetric, ...] = ()


class HighlightContext(Protocol):
    """What Today gives a source's `find`: the viewer, their local day, and Today's cache and error guard."""

    team: "Team"
    user: "User"
    today: date
    hidden: frozenset[str]
    scopes: frozenset[str] | None

    def allows(self, *required: str) -> bool: ...

    # Caches one value per team, property restrictions and day, so every viewer with the same
    # restrictions shares it. Never compute a per-viewer value here. Prefix `name` with the source name.
    def daily(self, name: str, compute: Callable[[], T]) -> T: ...

    def guard(self, name: str, provider: Callable[[], T], default: T) -> T: ...


@frozen
class HighlightSource:
    """A product's contribution to "For you today".

    A product declares its sources in `HIGHLIGHT_SOURCES` in `backend/facade/today_highlights.py`.
    Today finds that module by name, so a new source changes no file in Today.
    """

    # Unique across products and stable: Today keys stored results and analytics by it, so a rename breaks them.
    name: str
    find: Callable[[HighlightContext], HighlightFindings]
    # Today skips the source when the viewer's API scopes or access controls do not cover these.
    scopes: tuple[str, ...] = ()
    pulse_order: int = 0
    number_names: Callable[["Team", "User", list[str]], dict[str, str]] | None = None
