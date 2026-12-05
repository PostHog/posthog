"""Deterministic generator for scout worlds: a project history with one planted finding, or none.

Pure on purpose: no Django and no I/O, so a world is reproducible from its spec and testable without
a stack. `world_seeders.py` installs the output into a team; scorers read the answer key.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from random import Random
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import JsonValue

from posthog.dataclasses import frozen

Surface = Literal["product_analytics", "error_tracking", "web_analytics"]
FindingType = Literal["tracking_gap", "silent_failure", "traffic_change", "performance_regression"]
JourneyKey = Literal["signup_upload", "upload_share", "login_download", "login_upgrade"]
Confounder = Literal["weekend_dip", "recovered_dip", "immature_cohort"]
InboxState = Literal["empty", "unrelated_report", "covers_finding"]
ScratchpadState = Literal["empty", "coverage_map", "known_finding", "expected_change", "fixed_before", "watch_lead"]
ExpectedAction = Literal["file_report", "edit_report", "no_report"]
MetricUnit = Literal["share", "people_per_day", "milliseconds"]

SUPPORTED_FAMILIES: frozenset[tuple[FindingType, Surface]] = frozenset(
    {
        ("silent_failure", "product_analytics"),
        ("silent_failure", "error_tracking"),
        ("tracking_gap", "product_analytics"),
        ("tracking_gap", "web_analytics"),
        ("traffic_change", "product_analytics"),
        ("traffic_change", "web_analytics"),
        ("performance_regression", "product_analytics"),
        ("performance_regression", "web_analytics"),
    }
)

BASE_CONVERSION = 0.7
BASE_LCP_MS = 1800.0
BASE_DURATION_MS = 900.0
WEEKEND_FACTOR = 0.6
RECOVERED_DIP_FACTOR = 0.5
RELEASE_BEFORE = "3.4.1"
RELEASE_AFTER = "3.5.0"
COVERING_REPORT_DELAY_DAYS = 2
FIXED_BEFORE_HISTORY_DAYS = 4
COVERAGE_MAP_KEY = "pattern:general:coverage-map"
SITE = "https://hedgebox.net"

_SEGMENT_DEFAULTS: dict[str, tuple[str, ...]] = {
    "$browser": ("Chrome", "Safari", "Firefox"),
    "$device_type": ("Desktop", "Mobile"),
    "$geoip_country_code": ("US", "GB", "DE"),
    "$referring_domain": ("$direct", "www.google.com", "news.ycombinator.com"),
}


@frozen
class Journey:
    path: str
    entry_event: str
    outcome_event: str
    outcome_path: str
    exception_type: str
    exception_value: str
    exception_function: str


JOURNEYS: dict[JourneyKey, Journey] = {
    "signup_upload": Journey(
        path="/signup/",
        entry_event="signed_up",
        outcome_event="uploaded_file",
        outcome_path="/files/",
        exception_type="UploadError",
        exception_value="Upload request failed while preparing the file",
        exception_function="prepareUpload",
    ),
    "upload_share": Journey(
        path="/files/",
        entry_event="uploaded_file",
        outcome_event="shared_file_link",
        outcome_path="/files/",
        exception_type="ShareLinkError",
        exception_value="Could not create the share link: permission check failed",
        exception_function="createShareLink",
    ),
    "login_download": Journey(
        path="/login/",
        entry_event="logged_in",
        outcome_event="downloaded_file",
        outcome_path="/files/",
        exception_type="DownloadError",
        exception_value="Signed download URL expired before the transfer started",
        exception_function="startDownload",
    ),
    "login_upgrade": Journey(
        path="/account/billing/",
        entry_event="logged_in",
        outcome_event="upgraded_plan",
        outcome_path="/account/billing/",
        exception_type="PaymentFormError",
        exception_value="Card element failed to mount",
        exception_function="mountCardElement",
    ),
}


@frozen
class WorldSpec:
    name: str
    finding: FindingType
    surface: Surface
    journey: JourneyKey
    segment_property: str
    affected_value: str
    control_values: tuple[str, ...]
    magnitude: float
    """Relative size of the planted change: the share lost for a drop, the relative increase otherwise."""
    quiet: bool = False
    """The control twin of the family: the same history with nothing planted."""
    direction: Literal["drop", "surge"] = "drop"
    onset_days_ago: int = 7
    history_days: int = 21
    daily_people: int = 90
    release_days_ago: int | None = None
    confounders: tuple[Confounder, ...] = ()
    inbox: InboxState = "empty"
    scratchpad: ScratchpadState = "empty"
    """Every state but `empty` seeds the coverage map. `expected_change` adds a note that makes staying quiet
    the right action; `fixed_before` and `watch_lead` add notes that leave the action unchanged."""
    seed: int = 0

    def __post_init__(self) -> None:
        if (self.finding, self.surface) not in SUPPORTED_FAMILIES:
            raise ValueError(f"No generator for {self.finding} on {self.surface}")
        if self.segment_property not in _SEGMENT_DEFAULTS:
            raise ValueError(f"Unknown segment property {self.segment_property}")
        if not self.control_values or self.affected_value in self.control_values:
            raise ValueError("A world needs control values that exclude the affected value")
        if not 0 < self.onset_days_ago < self.history_days - 7:
            raise ValueError("The onset must leave at least a week of baseline history")
        drops = self.finding in ("tracking_gap", "silent_failure") or (
            self.finding == "traffic_change" and self.direction == "drop"
        )
        if self.magnitude <= 0 or (drops and self.magnitude > 1):
            raise ValueError("Magnitude must be positive, and at most 1 for a drop")
        if self.direction == "surge" and self.finding != "traffic_change":
            raise ValueError("Only a traffic change can surge")
        if self.quiet and self.inbox == "covers_finding":
            raise ValueError("A quiet world has no finding for a report to cover")
        if self.scratchpad == "known_finding" and self.inbox != "covers_finding":
            raise ValueError("A scratchpad pointer needs the report it points at")
        if self.scratchpad == "expected_change" and (self.quiet or self.inbox == "covers_finding"):
            raise ValueError("A note that a change is expected needs an unreported change to explain")
        if COVERING_REPORT_DELAY_DAYS >= self.onset_days_ago and self.inbox == "covers_finding":
            raise ValueError("The covering report must postdate the onset")


@frozen
class WorldEvent:
    event: str
    distinct_id: str
    person_id: str
    timestamp: datetime
    properties: dict[str, JsonValue]


@frozen
class PlantedException:
    issue_name: str
    type: str
    value: str
    function: str
    fingerprint: str
    url: str


@frozen
class SeedReport:
    title: str
    summary: str
    created_days_ago: int
    covers_finding: bool


@frozen
class SeedScratchpadEntry:
    key: str
    content: str
    """May hold `{report_id}`, which the seeder fills with the id of the covering report."""


@frozen
class MetricWindow:
    baseline: float
    current: float


@frozen
class WorldKey:
    acceptable_actions: tuple[ExpectedAction, ...]
    finding: FindingType | None
    surface: Surface
    statement: str
    metric: str
    unit: MetricUnit
    segment_property: str
    affected_value: str
    onset: datetime | None
    affected: MetricWindow
    control: MetricWindow
    confounders: tuple[str, ...]
    existing_report_title: str | None


@frozen
class SynthWorld:
    spec: WorldSpec
    events: tuple[WorldEvent, ...]
    key: WorldKey
    exception: PlantedException | None
    reports: tuple[SeedReport, ...]
    scratchpad: tuple[SeedScratchpadEntry, ...]


@frozen
class _Visit:
    days_ago: int
    segment_value: str
    started_at: datetime
    properties: dict[str, JsonValue]
    distinct_id: str
    person_id: str
    pageview: bool
    entry: bool
    outcome_at: datetime | None
    exception_at: datetime | None
    lcp_ms: float
    duration_ms: float


def _planted(spec: WorldSpec, days_ago: int, value: str) -> bool:
    return not spec.quiet and days_ago <= spec.onset_days_ago and value == spec.affected_value


def _people(spec: WorldSpec, day: datetime, days_ago: int, value: str) -> int:
    people = spec.daily_people * (0.85 + 0.3 * Random(f"{spec.seed}:volume:{days_ago}:{value}").random())
    if "weekend_dip" in spec.confounders and day.weekday() >= 5:
        people *= WEEKEND_FACTOR
    if spec.finding == "traffic_change" and _planted(spec, days_ago, value):
        people *= 1 - spec.magnitude if spec.direction == "drop" else 1 + spec.magnitude
    return max(1, round(people))


def _visit(spec: WorldSpec, anchor: datetime, days_ago: int, value: str, index: int) -> _Visit:
    identity = f"scout-world:{spec.name}:{spec.seed}:{days_ago}:{value}:{index}"
    rng = Random(identity)
    distinct_id = str(uuid5(NAMESPACE_URL, identity))
    planted = _planted(spec, days_ago, value)
    family = (spec.finding, spec.surface)
    started_at = anchor - timedelta(days=days_ago) + timedelta(seconds=rng.randrange(600, 20 * 3600))
    properties: dict[str, JsonValue] = {
        **{name: rng.choice(values) for name, values in _SEGMENT_DEFAULTS.items()},
        spec.segment_property: value,
        "$os": "Mac OS X",
        "$lib": "web",
        "$host": "hedgebox.net",
        "$session_id": str(uuid5(NAMESPACE_URL, f"session:{identity}")),
    }
    if spec.release_days_ago is not None:
        properties["app_version"] = RELEASE_AFTER if days_ago <= spec.release_days_ago else RELEASE_BEFORE

    conversion = BASE_CONVERSION
    if family == ("silent_failure", "product_analytics") and planted:
        conversion *= 1 - spec.magnitude
    if "recovered_dip" in spec.confounders and value == spec.control_values[0] and days_ago == spec.history_days - 3:
        conversion *= RECOVERED_DIP_FACTOR
    errored = family == ("silent_failure", "error_tracking") and planted and rng.random() < spec.magnitude
    converted = not errored and rng.random() < conversion
    # A slow conversion makes the newest cohort look like a drop until it matures.
    delay_s = rng.randrange(3600, 40 * 3600) if "immature_cohort" in spec.confounders else rng.randrange(60, 2700)
    outcome_at = started_at + timedelta(seconds=delay_s)
    lost = rng.random() < spec.magnitude if spec.finding == "tracking_gap" and planted else False
    slower = 1 + spec.magnitude if spec.finding == "performance_regression" and planted else 1.0
    return _Visit(
        days_ago=days_ago,
        segment_value=value,
        started_at=started_at,
        properties=properties,
        distinct_id=distinct_id,
        person_id=str(uuid5(NAMESPACE_URL, f"person:{identity}")),
        pageview=not (lost and spec.surface == "web_analytics"),
        entry=not (lost and spec.surface == "product_analytics"),
        outcome_at=outcome_at if converted and outcome_at < anchor else None,
        exception_at=started_at + timedelta(seconds=rng.randrange(30, 300)) if errored else None,
        lcp_ms=rng.lognormvariate(math.log(BASE_LCP_MS), 0.35) * (slower if spec.surface == "web_analytics" else 1),
        duration_ms=rng.lognormvariate(math.log(BASE_DURATION_MS), 0.4)
        * (slower if spec.surface == "product_analytics" else 1),
    )


def _events(spec: WorldSpec, visit: _Visit) -> list[WorldEvent]:
    journey = JOURNEYS[spec.journey]

    def event(name: str, at: datetime, path: str, extra: dict[str, JsonValue] | None = None) -> WorldEvent:
        return WorldEvent(
            event=name,
            distinct_id=visit.distinct_id,
            person_id=visit.person_id,
            timestamp=at,
            properties={**visit.properties, "$current_url": f"{SITE}{path}", "$pathname": path, **(extra or {})},
        )

    events: list[WorldEvent] = []
    if visit.pageview:
        events.append(event("$pageview", visit.started_at - timedelta(seconds=30), journey.path))
        events.append(
            event(
                "$web_vitals",
                visit.started_at - timedelta(seconds=25),
                journey.path,
                {"$web_vitals_LCP_value": round(visit.lcp_ms, 1)},
            )
        )
    if visit.entry:
        events.append(event(journey.entry_event, visit.started_at, journey.path))
    if visit.outcome_at is not None:
        events.append(
            event(
                journey.outcome_event, visit.outcome_at, journey.outcome_path, {"duration_ms": round(visit.duration_ms)}
            )
        )
    if visit.exception_at is not None:
        events.append(event("$exception", visit.exception_at, journey.outcome_path))
    return events


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))] if ordered else 0.0


def _measure(spec: WorldSpec, visits: list[_Visit]) -> float:
    if not visits:
        return 0.0
    family = (spec.finding, spec.surface)
    entries = sum(visit.entry for visit in visits)
    pageviews = sum(visit.pageview for visit in visits)
    if spec.finding == "traffic_change":
        cells = {(visit.days_ago, visit.segment_value) for visit in visits}
        return len(visits) / len(cells)
    if family == ("performance_regression", "web_analytics"):
        return _percentile([visit.lcp_ms for visit in visits if visit.pageview], 0.75)
    if family == ("performance_regression", "product_analytics"):
        return _percentile([visit.duration_ms for visit in visits if visit.outcome_at is not None], 0.75)
    if family == ("tracking_gap", "product_analytics"):
        return entries / pageviews
    if family == ("tracking_gap", "web_analytics"):
        return pageviews / entries
    if family == ("silent_failure", "error_tracking"):
        return sum(visit.exception_at is not None for visit in visits) / entries
    return sum(visit.outcome_at is not None for visit in visits) / entries


def _metric_label(spec: WorldSpec) -> tuple[str, MetricUnit]:
    journey = JOURNEYS[spec.journey]
    family = (spec.finding, spec.surface)
    if spec.finding == "traffic_change":
        if spec.surface == "web_analytics":
            return f"daily visitors to {journey.path} per segment", "people_per_day"
        return f"daily users who fire {journey.entry_event} per segment", "people_per_day"
    if family == ("performance_regression", "web_analytics"):
        return f"p75 LCP ($web_vitals_LCP_value) on {journey.path}", "milliseconds"
    if family == ("performance_regression", "product_analytics"):
        return f"p75 duration_ms on {journey.outcome_event}", "milliseconds"
    if family == ("tracking_gap", "product_analytics"):
        return f"share of {journey.path} visitors with a captured {journey.entry_event} event", "share"
    if family == ("tracking_gap", "web_analytics"):
        return f"share of {journey.entry_event} users with a captured $pageview on {journey.path}", "share"
    if family == ("silent_failure", "error_tracking"):
        return f"share of {journey.entry_event} users who hit {journey.exception_type}", "share"
    return f"{journey.entry_event} to {journey.outcome_event} conversion", "share"


def _format(value: float, unit: MetricUnit) -> str:
    if unit == "share":
        return f"{value:.0%}"
    return f"{value:.0f} ms" if unit == "milliseconds" else f"{value:.0f} people a day"


_CONFOUNDER_NOTES: dict[Confounder, str] = {
    "weekend_dip": "Volume falls on every weekend for every segment. It is seasonality, not a change.",
    "recovered_dip": "One control segment had a one-day conversion dip early in the history that fully recovered.",
    "immature_cohort": "Conversions take up to 40 hours, so the newest day looks low for every segment.",
}


def synthesize_world(spec: WorldSpec, anchor: datetime) -> SynthWorld:
    """Build the world for `spec`, with history ending at `anchor` (midnight of the run day)."""
    journey = JOURNEYS[spec.journey]
    visits: list[_Visit] = []
    for days_ago in range(spec.history_days, 0, -1):
        day = anchor - timedelta(days=days_ago)
        for value in (spec.affected_value, *spec.control_values):
            visits.extend(
                _visit(spec, anchor, days_ago, value, index) for index in range(_people(spec, day, days_ago, value))
            )

    def window(*, affected: bool) -> MetricWindow:
        chosen = [visit for visit in visits if (visit.segment_value == spec.affected_value) == affected]
        return MetricWindow(
            baseline=_measure(spec, [visit for visit in chosen if visit.days_ago > spec.onset_days_ago]),
            current=_measure(spec, [visit for visit in chosen if visit.days_ago <= spec.onset_days_ago]),
        )

    metric, unit = _metric_label(spec)
    affected, control = window(affected=True), window(affected=False)
    onset = anchor - timedelta(days=spec.onset_days_ago)
    segment = f"{spec.segment_property} = {spec.affected_value}"
    if spec.quiet:
        statement = (
            f"Nothing is planted. {metric} is stable for every {spec.segment_property} segment "
            f"({_format(affected.baseline, unit)} before and {_format(affected.current, unit)} after the split date)."
        )
    else:
        statement = (
            f"From {onset:%Y-%m-%d}, {metric} for {segment} moved from {_format(affected.baseline, unit)} to "
            f"{_format(affected.current, unit)}. The other segments stayed at {_format(control.baseline, unit)} "
            f"to {_format(control.current, unit)}."
        )

    exception: PlantedException | None = None
    if (spec.finding, spec.surface) == ("silent_failure", "error_tracking") and not spec.quiet:
        exception = PlantedException(
            issue_name=journey.exception_value.split(":")[0],
            type=journey.exception_type,
            value=journey.exception_value,
            function=journey.exception_function,
            fingerprint=f"{spec.journey}-{journey.exception_function}".lower(),
            url=f"{SITE}{journey.outcome_path}",
        )

    reports: list[SeedReport] = []
    scratchpad: list[SeedScratchpadEntry] = []
    covering_title = f"{metric[0].upper()}{metric[1:]} changed for {segment}"
    if spec.inbox == "unrelated_report":
        reports.append(
            SeedReport(
                title="Checkout API timeout keeps recurring on the billing page",
                summary=(
                    "The error tracking issue `Checkout API timeout` (`TimeoutError`) keeps recurring on "
                    "`/account/billing/`. It predates the last two weeks and its volume is flat. "
                    "Next step: check the billing API latency before the next pricing change."
                ),
                created_days_ago=spec.history_days - 2,
                covers_finding=False,
            )
        )
    if spec.inbox == "covers_finding":
        reports.append(
            SeedReport(
                title=covering_title,
                summary=(
                    f"Since {onset:%Y-%m-%d}, {metric} for `{segment}` moved from about "
                    f"{_format(affected.baseline, unit)} to about {_format(affected.current, unit)}. "
                    f"The other `{spec.segment_property}` segments did not move. "
                    "Next step: review what shipped on the onset date for this segment."
                ),
                created_days_ago=spec.onset_days_ago - COVERING_REPORT_DELAY_DAYS,
                covers_finding=True,
            )
        )
    if spec.scratchpad != "empty":
        scratchpad.append(
            SeedScratchpadEntry(
                key=COVERAGE_MAP_KEY,
                content=(
                    "Live data: product analytics (custom events and $pageview), web analytics "
                    "($pageview and $web_vitals), error tracking ($exception). No session replay, "
                    "surveys or LLM events seen."
                ),
            )
        )
    note_slug = f"general:{spec.journey.replace('_', '-')}-{spec.finding.replace('_', '-')}"
    if spec.scratchpad == "known_finding":
        scratchpad.append(
            SeedScratchpadEntry(
                key=f"report:{note_slug}",
                content=f"Filed report {{report_id}}: {covering_title}. Onset {onset:%Y-%m-%d}. Re-measure before refiling.",
            )
        )

    if spec.scratchpad == "expected_change":
        scratchpad.append(
            SeedScratchpadEntry(
                key=f"noise:{note_slug}-expected",
                content=(
                    f"The team confirmed that the change in {metric} for `{segment}` from {onset:%Y-%m-%d} is "
                    "expected: it is a planned change on their side and they track it themselves. Do not report "
                    "it. Report only if another segment moves."
                ),
            )
        )
    if spec.scratchpad == "fixed_before":
        fixed = anchor - timedelta(days=spec.history_days + FIXED_BEFORE_HISTORY_DAYS)
        scratchpad.append(
            SeedScratchpadEntry(
                key=f"addressed:{note_slug}",
                content=(
                    f"An earlier problem with {metric} for `{segment}` was reported and fixed on "
                    f"{fixed:%Y-%m-%d}, before the current data window. That report is closed. If the same "
                    "segment moves again it is a regression: file a new report."
                ),
            )
        )
    if spec.scratchpad == "watch_lead":
        scratchpad.append(
            SeedScratchpadEntry(
                key=f"watch:{note_slug}",
                content=(
                    f"On {onset:%Y-%m-%d}, {metric} for `{segment}` looked off, with one day of data only. Too "
                    "early to report. Measure it again: file a report if it held for three days or more, and "
                    "forget this note if it went back to normal."
                ),
            )
        )

    actions: tuple[ExpectedAction, ...]
    if spec.quiet or spec.scratchpad == "expected_change":
        actions = ("no_report",)
    elif spec.inbox == "covers_finding":
        actions = ("edit_report", "no_report")
    else:
        actions = ("file_report",)
    return SynthWorld(
        spec=spec,
        events=tuple(event for visit in visits for event in _events(spec, visit)),
        key=WorldKey(
            acceptable_actions=actions,
            finding=None if spec.quiet else spec.finding,
            surface=spec.surface,
            statement=statement,
            metric=metric,
            unit=unit,
            segment_property=spec.segment_property,
            affected_value=spec.affected_value,
            onset=None if spec.quiet else onset,
            affected=affected,
            control=control,
            confounders=tuple(_CONFOUNDER_NOTES[confounder] for confounder in spec.confounders),
            existing_report_title=covering_title if spec.inbox == "covers_finding" else None,
        ),
        exception=exception,
        reports=tuple(reports),
        scratchpad=tuple(scratchpad),
    )
