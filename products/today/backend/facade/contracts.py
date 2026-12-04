"""Contract types for today: what the product returns to its API, MCP tools and other products."""

from dataclasses import field
from datetime import date, datetime
from typing import Any

from pydantic.dataclasses import dataclass

from posthog.dataclasses import frozen

from products.highlights.backend.facade.contracts import HighlightMetric
from products.highlights.backend.facade.enums import HighlightInterval, HighlightLabel, HighlightMetricReason

from .enums import (
    CitedSource,
    FigureSourceKind,
    FigureText,
    HighlightPinStatus,
    HighlightPriority,
    HighlightsStatus,
    HogAccessory,
    ImpactNumberKey,
    KeyClauseRole,
    PlaceItemKind,
    PulseSlotStatus,
    RailDisplay,
    SeasonalActionKind,
    SeasonalItemIcon,
    WrappedStatus,
)


@dataclass(frozen=True)
class PullRequestLink:
    url: str
    number: int


@dataclass(frozen=True)
class CodeFile:
    repo: str
    path: str


@dataclass(frozen=True)
class PreviewLine:
    text: str
    quiet: bool


@dataclass(frozen=True)
class PageLink:
    url: str
    text: str


@dataclass(frozen=True)
class SignalPreview:
    hint: str
    code: list[CodeFile]
    block: list[PreviewLine]
    text: str
    facts: list[str]
    link: PageLink | None
    link_label: str | None


@dataclass(frozen=True)
class RecordingTarget:
    session_id: str
    start_at: datetime | None
    offset: str | None
    seek_seconds: int | None


@dataclass(frozen=True)
class SignalView:
    signal_id: str
    source_product: str
    source_type: str
    source_id: str
    content: str
    timestamp: datetime
    extra: dict[str, Any]
    headline: str
    lead: str
    meta: str
    cited: CitedSource | None
    recording: RecordingTarget | None
    link: PageLink | None
    preview: SignalPreview | None


@dataclass(frozen=True)
class ImpactWorking:
    expression: str
    result: str


@dataclass(frozen=True)
class ImpactNumber:
    key: ImpactNumberKey
    value: str
    sentence: str
    signal: SignalView | None
    values: list[str]
    working: ImpactWorking | None


@dataclass(frozen=True)
class ReportPage:
    lead: str
    proposal: str
    impact_sentence: str
    named_pull_request: PullRequestLink | None
    solution_names_pull_request: bool
    evidence: list[SignalView]
    source_count: int
    impact_numbers: list[ImpactNumber]
    last_seen: datetime | None


@dataclass(frozen=True)
class KeyClause:
    start: int
    end: int
    role: KeyClauseRole
    expansion: list[str]


@dataclass(frozen=True)
class ReportKeyClauses:
    lead: list[KeyClause]
    impact: list[KeyClause]
    proposal: list[KeyClause]


@dataclass(frozen=True)
class FigureQuote:
    kind: FigureSourceKind
    signal: SignalView | None
    at: datetime
    sentence: str
    start: int
    end: int


@dataclass(frozen=True)
class FigureMark:
    text: FigureText
    start: int
    end: int
    figure: str
    quote: FigureQuote


class JevTimedOut(Exception):
    pass


@dataclass(frozen=True)
class HighlightItem:
    key: str
    source: str
    label: HighlightLabel
    priority: HighlightPriority
    title: str
    detail: str
    url: str | None
    series: list[float] | None
    score: float
    # Results stored before this field existed have no product.
    product: str | None = None


@dataclass(frozen=True)
class PulsePin:
    key: str
    name: str
    dashboard_id: int | None = None


@dataclass(frozen=True)
class HiddenPulseNumber:
    key: str
    name: str


@dataclass(frozen=True)
class PulsePins:
    pins: list[PulsePin]
    hidden: list[HiddenPulseNumber] = field(default_factory=list)


@dataclass(frozen=True)
class HiddenPulseNumbers:
    hidden: list[HiddenPulseNumber]


@dataclass(frozen=True)
class HighlightPin:
    key: str
    status: HighlightPinStatus


@frozen
class PulseSlot:
    key: str
    name: str
    reason: HighlightMetricReason | None = None
    status: PulseSlotStatus = PulseSlotStatus.PENDING
    url: str | None = None
    interval: HighlightInterval | None = None


@dataclass(frozen=True)
class Highlights:
    status: HighlightsStatus
    generated_at: datetime | None
    day: date
    refresh_at: datetime
    pulse: list[HighlightMetric]
    items: list[HighlightItem]
    pins: list[HighlightPin] = field(default_factory=list)
    pulse_slots: list[PulseSlot] | None = None


@frozen
class HighlightDetection:
    """A notable move in a series, as `highlight_trends.detect` reports it."""

    kind: str
    strength: float
    direction: int
    pct: float | None = None
    now: float | None = None
    usual: float | None = None
    weekday: str | None = None
    same_weekday: bool = False


@dataclass(frozen=True)
class SeasonalAction:
    kind: SeasonalActionKind
    prompt: str | None = None
    path: str | None = None
    button_text: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class SeasonalChoice:
    key: str
    title: str
    detail: str
    path: str
    button_text: str
    done: bool


@dataclass(frozen=True)
class SeasonalChecklistItem:
    key: str
    title: str
    description: str
    icon: SeasonalItemIcon | None
    action: SeasonalAction
    done: bool | None
    choices: list[SeasonalChoice] = field(default_factory=list)
    choices_title: str | None = None


@dataclass(frozen=True)
class SeasonalChecklist:
    campaign: str
    title: str
    description: str
    reason: str | None
    badge: str | None
    bubble: str
    done_title: str
    done_description: str
    accessories: list[HogAccessory]
    snow: bool
    lights: bool
    items: list[SeasonalChecklistItem]
    completed_keys: list[str] = field(default_factory=list)
    dismissed: bool = False


@dataclass(frozen=True)
class Wrapped:
    status: WrappedStatus
    year: int
    # The script the player runs, in the shape `logic/wrapped/script.py` builds. None until the status is ready.
    script: dict[str, Any] | None = None


@dataclass(frozen=True)
class SeasonalProgress:
    campaign: str
    completed_keys: list[str]
    dismissed: bool


@dataclass(frozen=True)
class PlaceItem:
    id: str
    kind: PlaceItemKind
    label: str
    href: str | None = None
    type: str | None = None
    icon_type: str | None = None
    icon_color: list[str] | None = None
    name: str | None = None
    icon: str | None = None


@dataclass(frozen=True)
class PlaceLinkTarget:
    href: str
    label: str
    type: str | None = None
    icon_type: str | None = None
    icon_color: list[str] | None = None


@dataclass(frozen=True)
class Place:
    id: str
    name: str
    icon: str
    items: list[PlaceItem]
    show_pinned: bool = True
    show_recents: bool = True
    all_products: bool = False
    builtin: str | None = None
    home_href: str | None = None
    link: PlaceLinkTarget | None = None


@dataclass(frozen=True)
class Places:
    places: list[Place] | None
    rail_display: RailDisplay
    version: int


@dataclass(frozen=True)
class PlaceItemDraft:
    kind: PlaceItemKind
    label: str
    href: str | None = None
    type: str | None = None
    icon: str | None = None


class PlacesNotStarted(Exception):
    """The person has not opened the new navigation yet, so no places are stored to change."""


class PlaceNotFound(Exception):
    pass


class PlacesConflict(Exception):
    def __init__(self, current: Places) -> None:
        super().__init__("The places changed since they were read.")
        self.current = current


class PlacesInvalid(Exception):
    pass
