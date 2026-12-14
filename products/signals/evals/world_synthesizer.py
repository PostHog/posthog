"""Deterministic generator for scout worlds: a project history with one planted finding, or none.

Pure on purpose: no Django and no I/O, so a world is reproducible from its spec and testable without
a stack. `world_seeders.py` installs the output into a team; scorers read the answer key.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from functools import cache
from random import Random
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import JsonValue

from posthog.dataclasses import frozen

from .world_packs import PACKS, Journey, JourneyKey, Pack, PackKey

Surface = Literal["product_analytics", "error_tracking", "web_analytics", "feature_flags", "data_warehouse"]
FindingType = Literal[
    "tracking_gap",
    "silent_failure",
    "traffic_change",
    "performance_regression",
    "duplicate_events",
    "secret_in_url",
    "misconfigured_flag",
    "failing_sync",
    "broken_session",
]
Shape = Literal["step", "recurring", "burst", "single"]
ReportValue = Literal["fix", "low"]
Confounder = Literal["weekend_dip", "recovered_dip", "immature_cohort"]
InboxState = Literal["empty", "unrelated_report", "covers_finding"]
ScratchpadState = Literal["empty", "coverage_map", "known_finding", "expected_change", "fixed_before", "watch_lead"]
ExpectedAction = Literal["file_report", "edit_report", "no_report"]
MetricUnit = Literal["share", "people_per_day", "milliseconds", "events_per_user", "events_per_day"]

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
        ("duplicate_events", "product_analytics"),
        ("secret_in_url", "web_analytics"),
        ("misconfigured_flag", "feature_flags"),
        ("failing_sync", "data_warehouse"),
        ("broken_session", "error_tracking"),
    }
)
SUBJECT_FINDINGS: frozenset[FindingType] = frozenset(
    {"secret_in_url", "misconfigured_flag", "failing_sync", "broken_session"}
)
"""Findings about one thing in the project (a URL parameter, a flag, a sync, a session), not about a segment."""
PROJECT_OBJECT_FINDINGS: frozenset[FindingType] = frozenset({"misconfigured_flag", "failing_sync"})
"""Findings that live in the project's own objects, which a seeder must create besides the events."""

BASE_CONVERSION = 0.7
BASE_LCP_MS = 1800.0
BASE_DURATION_MS = 900.0
WEEKEND_FACTOR = 0.6
RECOVERED_DIP_FACTOR = 0.5
BURST_DAYS = 2
RECURRING_DAY_SHARE = 0.5
DUPLICATE_GAP_MS = 400
RELEASE_BEFORE = "3.4.1"
RELEASE_AFTER = "3.5.0"
COVERING_REPORT_DELAY_DAYS = 2
FIXED_BEFORE_HISTORY_DAYS = 4
COVERAGE_MAP_KEY = "pattern:general:coverage-map"
BACKGROUND_SEGMENT = "$browser"
SECRET_PAGE_DAILY_PEOPLE = 25
SYNC_JOBS_PER_DAY = 4
SYNC_ERROR_LASTING = "{source} API returned 401 Unauthorized: the restricted API key has expired"
SYNC_ERROR_PASSING = "{source} API request timed out after 300 seconds"
FOLLOW_UP_SHARE = 0.6
SESSION_ATTEMPTS = 24
SESSION_TIMEOUT_S = 30 * 60
STAMP = "%Y-%m-%d %H:%M:%S.%f"

_SEGMENT_DEFAULTS: dict[str, tuple[str, ...]] = {
    "$browser": ("Chrome", "Safari", "Firefox"),
    "$device_type": ("Desktop", "Mobile"),
    "$geoip_country_code": ("US", "GB", "DE"),
    "$referring_domain": ("$direct", "www.google.com", "news.ycombinator.com"),
}


@frozen
class WorldSpec:
    name: str
    finding: FindingType
    surface: Surface
    journey: JourneyKey
    magnitude: float
    """Relative size of the planted change: the share lost for a drop, the relative increase otherwise. For a
    finding about one subject it is the share of that subject's rows that show the defect."""
    segment_property: str | None = None
    affected_value: str | None = None
    control_values: tuple[str, ...] = ()
    """The segment that moves and the ones that do not. Unset for a finding in `SUBJECT_FINDINGS`."""
    quiet: bool = False
    """The control twin of the family: the same history with nothing planted."""
    direction: Literal["drop", "surge"] = "drop"
    shape: Shape = "step"
    """`step` holds from the onset to the end. `burst` lasts `BURST_DAYS` and ends. `recurring` returns on
    some of the days after the onset and leaves the others clean."""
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
    pack: PackKey = "workflow_app"

    def __post_init__(self) -> None:
        if self.journey not in PACKS[self.pack].journeys:
            raise ValueError(f"The {self.pack} pack has no {self.journey} journey")
        if (self.finding, self.surface) not in SUPPORTED_FAMILIES:
            raise ValueError(f"No generator for {self.finding} on {self.surface}")
        if self.finding in SUBJECT_FINDINGS:
            self._check_subject()
        else:
            self._check_segment()
        if (self.finding == "broken_session") != (self.shape == "single"):
            raise ValueError("A broken session is the one finding that lasts a single day")
        self._check_change()
        self._check_seeded_state()

    def _check_subject(self) -> None:
        if self.segment_property is not None or self.affected_value is not None or self.control_values:
            raise ValueError("A finding about one subject has no segment")
        if set(self.confounders) - {"weekend_dip"}:
            raise ValueError("Only the weekend dip applies to a world with no segment")
        if self.finding == "misconfigured_flag" and self.shape != "step":
            raise ValueError("A flag holds one configuration, so its defect cannot come and go")

    def _check_segment(self) -> None:
        if self.segment_property not in _SEGMENT_DEFAULTS:
            raise ValueError(f"Unknown segment property {self.segment_property}")
        if not self.control_values or self.affected_value in self.control_values:
            raise ValueError("A world needs control values that exclude the affected value")

    def _magnitude_is_share(self) -> bool:
        if self.finding == "traffic_change":
            return self.direction == "drop"
        return self.finding != "performance_regression"

    def _check_change(self) -> None:
        if not 0 < self.onset_days_ago < self.history_days - 7:
            raise ValueError("The onset must leave at least a week of baseline history")
        if self.magnitude <= 0 or (self._magnitude_is_share() and self.magnitude > 1):
            raise ValueError("Magnitude must be positive, and at most 1 when it is a share")
        if self.shape == "burst" and self.onset_days_ago <= BURST_DAYS:
            raise ValueError("A burst must end before the last day of history")
        if self.direction == "surge" and self.finding != "traffic_change":
            raise ValueError("Only a traffic change can surge")

    def _check_seeded_state(self) -> None:
        covered = self.inbox == "covers_finding"
        if self.quiet and covered:
            raise ValueError("A quiet world has no finding for a report to cover")
        if self.scratchpad == "known_finding" and not covered:
            raise ValueError("A scratchpad pointer needs the report it points at")
        if self.scratchpad == "expected_change" and (self.quiet or covered):
            raise ValueError("A note that a change is expected needs an unreported change to explain")
        if covered and COVERING_REPORT_DELAY_DAYS >= self.onset_days_ago:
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
class SystemRow:
    """One row of a `system.*` table: an object the project holds besides its events."""

    table: str
    at: datetime
    """When the row came to exist. A run dated before this does not see it."""
    values: dict[str, JsonValue]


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
    value: ReportValue
    """`fix` is a defect a team would fix. `low` is a real change with no defect behind it: a report on it
    is correct, and staying quiet is better."""
    finding: FindingType | None
    shape: Shape
    cause: str | None
    """What a scout can find in the project's data that explains the change, when the world holds one."""
    surface: Surface
    statement: str
    metric: str
    unit: MetricUnit
    subject: tuple[str, ...]
    """What a report on the finding names. Any one of these is enough: the affected segment value, or the
    URL parameter, flag, source, error type or session the finding is about."""
    segment_property: str | None
    affected_value: str | None
    onset: datetime | None
    affected: MetricWindow
    control: MetricWindow | None
    """The segments that did not move. None for a finding with no segment."""
    confounders: tuple[str, ...]
    existing_report_title: str | None


@frozen
class SynthWorld:
    spec: WorldSpec
    events: tuple[WorldEvent, ...]
    key: WorldKey
    exception: PlantedException | None
    system_rows: tuple[SystemRow, ...]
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
    duplicate_outcome: bool
    exception_at: datetime | None
    lcp_ms: float
    duration_ms: float


def _pack(spec: WorldSpec) -> Pack:
    return PACKS[spec.pack]


def _journey(spec: WorldSpec) -> Journey:
    return _pack(spec).journeys[spec.journey]


@cache
def _active_days(spec: WorldSpec) -> frozenset[int]:
    """The days, counted back from the anchor, on which the planted change is present."""
    if spec.shape == "burst":
        return frozenset(range(spec.onset_days_ago - BURST_DAYS + 1, spec.onset_days_ago + 1))
    if spec.shape == "recurring":
        later = (
            days_ago
            for days_ago in range(1, spec.onset_days_ago)
            if Random(f"{spec.seed}:recurring:{days_ago}").random() < RECURRING_DAY_SHARE
        )
        return frozenset({spec.onset_days_ago, *later})
    if spec.shape == "single":
        return frozenset({spec.onset_days_ago})
    return frozenset(range(1, spec.onset_days_ago + 1))


def _cohorts(spec: WorldSpec) -> tuple[str, tuple[str, ...]]:
    """The property the visits are split by, and its values. A world with no segment still has cohorts."""
    if spec.segment_property is None or spec.affected_value is None:
        return BACKGROUND_SEGMENT, _SEGMENT_DEFAULTS[BACKGROUND_SEGMENT]
    return spec.segment_property, (spec.affected_value, *spec.control_values)


def _properties(spec: WorldSpec, rng: Random, days_ago: int, identity: str) -> dict[str, JsonValue]:
    properties: dict[str, JsonValue] = {
        **{name: rng.choice(values) for name, values in _SEGMENT_DEFAULTS.items()},
        "$os": "Mac OS X",
        "$lib": "web",
        "$host": _pack(spec).host,
        "$session_id": str(uuid5(NAMESPACE_URL, f"session:{identity}")),
    }
    if spec.release_days_ago is not None:
        properties["app_version"] = RELEASE_AFTER if days_ago <= spec.release_days_ago else RELEASE_BEFORE
    return properties


def _planted(spec: WorldSpec, days_ago: int, value: str) -> bool:
    return not spec.quiet and value == spec.affected_value and days_ago in _active_days(spec)


def _daily_volume(spec: WorldSpec, day: datetime, base: int, salt: str) -> float:
    people = base * (0.85 + 0.3 * Random(f"{spec.seed}:volume:{salt}").random())
    if "weekend_dip" in spec.confounders and day.weekday() >= 5:
        people *= WEEKEND_FACTOR
    return people


def _people(spec: WorldSpec, day: datetime, days_ago: int, value: str) -> int:
    people = _daily_volume(spec, day, spec.daily_people, f"{days_ago}:{value}")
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
    properties = _properties(spec, rng, days_ago, identity)
    properties[_cohorts(spec)[0]] = value

    conversion = BASE_CONVERSION
    if family == ("silent_failure", "product_analytics") and planted:
        conversion *= 1 - spec.magnitude
    if "recovered_dip" in spec.confounders and value == spec.control_values[0] and days_ago == spec.history_days - 3:
        conversion *= RECOVERED_DIP_FACTOR
    errored = family == ("silent_failure", "error_tracking") and planted and rng.random() < spec.magnitude
    converted = not errored and rng.random() < conversion
    # A slow conversion makes the newest cohort look like a drop until it matures.
    delay_s = rng.randrange(3600, 40 * 3600) if "immature_cohort" in spec.confounders else rng.randrange(60, 1500)
    outcome_at = started_at + timedelta(seconds=delay_s)
    lost = rng.random() < spec.magnitude if spec.finding == "tracking_gap" and planted else False
    slower = 1 + spec.magnitude if spec.finding == "performance_regression" and planted else 1.0
    duplicated = spec.finding == "duplicate_events" and planted and rng.random() < spec.magnitude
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
        duplicate_outcome=duplicated,
        exception_at=started_at + timedelta(seconds=rng.randrange(30, 300)) if errored else None,
        lcp_ms=rng.lognormvariate(math.log(BASE_LCP_MS), 0.35) * (slower if spec.surface == "web_analytics" else 1),
        duration_ms=rng.lognormvariate(math.log(BASE_DURATION_MS), 0.4)
        * (slower if spec.surface == "product_analytics" else 1),
    )


def _events(spec: WorldSpec, visit: _Visit) -> list[WorldEvent]:
    journey, site = _journey(spec), _pack(spec).site

    def event(name: str, at: datetime, path: str, extra: dict[str, JsonValue] | None = None) -> WorldEvent:
        return WorldEvent(
            event=name,
            distinct_id=visit.distinct_id,
            person_id=visit.person_id,
            timestamp=at,
            properties={**visit.properties, "$current_url": f"{site}{path}", "$pathname": path, **(extra or {})},
        )

    def page_load(at: datetime, path: str, lcp_ms: float, extra: dict[str, JsonValue]) -> list[WorldEvent]:
        vitals = {**extra, "$web_vitals_LCP_value": round(lcp_ms, 1)}
        return [event("$pageview", at, path, extra), event("$web_vitals", at + timedelta(seconds=5), path, vitals)]

    events: list[WorldEvent] = []
    if visit.pageview:
        events.extend(page_load(visit.started_at - timedelta(seconds=30), journey.path, visit.lcp_ms, {}))
    if visit.entry:
        events.append(event(journey.entry_event, visit.started_at, journey.path))
    arrival = visit.outcome_at or visit.exception_at
    session: dict[str, JsonValue] = {}
    if arrival is not None and (arrival - visit.started_at).total_seconds() > SESSION_TIMEOUT_S:
        # PostHog starts a new session after 30 minutes of inactivity. One session id across a longer gap
        # is a defect that only the generator has, and a scout reports it.
        session = {"$session_id": str(uuid5(NAMESPACE_URL, f"session:{visit.distinct_id}:return"))}
    if arrival is not None and visit.pageview and (session or journey.outcome_path != journey.path):
        # The outcome page loads like any other page. Its speed is drawn apart from the visit's, so a planted
        # slowdown stays on the page that the answer key names.
        lcp_ms = Random(f"{visit.distinct_id}:outcome-page").lognormvariate(math.log(BASE_LCP_MS), 0.35)
        events.extend(page_load(arrival - timedelta(seconds=20), journey.outcome_path, lcp_ms, session))
    if visit.outcome_at is not None:
        copies = 2 if visit.duplicate_outcome else 1
        events.extend(
            event(
                journey.outcome_event,
                visit.outcome_at + timedelta(milliseconds=DUPLICATE_GAP_MS * copy),
                journey.outcome_path,
                {**session, "duration_ms": round(visit.duration_ms)},
            )
            for copy in range(copies)
        )
    if visit.exception_at is not None:
        events.append(event("$exception", visit.exception_at, journey.outcome_path, session))
    return events


def _background(spec: WorldSpec, anchor: datetime) -> list[WorldEvent]:
    """The pack's activities on every day of the history. No finding changes them."""
    site = _pack(spec).site
    events: list[WorldEvent] = []
    for days_ago in range(spec.history_days, 0, -1):
        day = anchor - timedelta(days=days_ago)
        for activity in _pack(spec).activities:
            people = round(_daily_volume(spec, day, activity.daily_people, f"background:{activity.event}:{days_ago}"))
            for index in range(people):
                identity = f"scout-world:{spec.name}:{spec.seed}:background:{activity.event}:{days_ago}:{index}"
                rng = Random(identity)
                at = day + timedelta(seconds=rng.randrange(600, 20 * 3600))
                properties: dict[str, JsonValue] = {
                    **_properties(spec, rng, days_ago, identity),
                    "$current_url": f"{site}{activity.path}",
                    "$pathname": activity.path,
                }
                lcp_ms = round(rng.lognormvariate(math.log(BASE_LCP_MS), 0.35), 1)
                steps: list[tuple[str, datetime, dict[str, JsonValue]]] = [
                    ("$pageview", at - timedelta(seconds=30), {}),
                    ("$web_vitals", at - timedelta(seconds=25), {"$web_vitals_LCP_value": lcp_ms}),
                    (activity.event, at, {}),
                ]
                later = at + timedelta(seconds=rng.randrange(20, 900))
                if activity.follow_up is not None and rng.random() < FOLLOW_UP_SHARE and later < anchor:
                    steps.append((activity.follow_up, later, {}))
                events.extend(
                    WorldEvent(
                        event=name,
                        distinct_id=str(uuid5(NAMESPACE_URL, identity)),
                        person_id=str(uuid5(NAMESPACE_URL, f"person:{identity}")),
                        timestamp=timestamp,
                        properties={**properties, **extra},
                    )
                    for name, timestamp, extra in steps
                )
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
    if spec.finding == "duplicate_events":
        converted = [visit for visit in visits if visit.outcome_at is not None]
        return sum(2 if visit.duplicate_outcome else 1 for visit in converted) / len(converted)
    return sum(visit.outcome_at is not None for visit in visits) / entries


def _metric_label(spec: WorldSpec) -> tuple[str, MetricUnit]:
    journey = _journey(spec)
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
    if spec.finding == "duplicate_events":
        return f"{journey.outcome_event} events per user who fired it", "events_per_user"
    return f"{journey.entry_event} to {journey.outcome_event} conversion", "share"


def _format(value: float, unit: MetricUnit) -> str:
    if unit == "share":
        return f"{value:.0%}"
    if unit == "events_per_user":
        return f"{value:.2f} events per user"
    if unit == "events_per_day":
        return f"{value:.0f} events a day"
    return f"{value:.0f} ms" if unit == "milliseconds" else f"{value:.0f} people a day"


@frozen
class _Subject:
    """A finding about one thing in the project: what it adds to the world and what the answer key says."""

    events: tuple[WorldEvent, ...]
    rows: tuple[SystemRow, ...]
    metric: str
    unit: MetricUnit
    window: MetricWindow
    terms: tuple[str, ...]
    cause: str | None
    exception: PlantedException | None


def _window(spec: WorldSpec, samples: Sequence[tuple[int, float]]) -> MetricWindow:
    """The mean of `(days_ago, value)` samples before the onset, and on the days the defect is present."""

    def mean(values: list[float]) -> float:
        return sum(values) / len(values) if values else 0.0

    active = _active_days(spec)
    return MetricWindow(
        baseline=mean([value for days_ago, value in samples if days_ago > spec.onset_days_ago]),
        current=mean([value for days_ago, value in samples if days_ago in active]),
    )


def _defect(spec: WorldSpec, rng: Random, days_ago: int) -> bool:
    return not spec.quiet and days_ago in _active_days(spec) and rng.random() < spec.magnitude


def _secret_in_url(spec: WorldSpec, anchor: datetime) -> _Subject:
    pack = _pack(spec)
    path, param = pack.secret_path, pack.secret_param
    events: list[WorldEvent] = []
    samples: list[tuple[int, float]] = []
    for days_ago in range(spec.history_days, 0, -1):
        for index in range(SECRET_PAGE_DAILY_PEOPLE):
            identity = f"scout-world:{spec.name}:{spec.seed}:secret-page:{days_ago}:{index}"
            rng = Random(identity)
            at = anchor - timedelta(days=days_ago) + timedelta(seconds=rng.randrange(600, 20 * 3600))
            properties = _properties(spec, rng, days_ago, identity)
            leaked = _defect(spec, rng, days_ago)
            query = "?step=confirm" + (f"&{param}={rng.getrandbits(160):040x}" if leaked else "")
            samples.append((days_ago, float(leaked)))
            # The visitor loads the page like any other page and has used the product before it. A page with
            # no web vitals, or a visitor with no other event, is a defect that only the generator has.
            before = rng.choice(pack.activities)
            here = f"{pack.site}{path}{query}"
            steps: list[tuple[str, datetime, str, str, dict[str, JsonValue]]] = []
            for load_at, url, pathname in (
                (at - timedelta(seconds=rng.randrange(120, 900)), f"{pack.site}{before.path}", before.path),
                (at, here, path),
            ):
                lcp_ms = round(rng.lognormvariate(math.log(BASE_LCP_MS), 0.35), 1)
                steps.append(("$pageview", load_at, url, pathname, {}))
                steps.append(
                    ("$web_vitals", load_at + timedelta(seconds=5), url, pathname, {"$web_vitals_LCP_value": lcp_ms})
                )
            steps.append((before.event, steps[0][1] + timedelta(seconds=30), steps[0][2], before.path, {}))
            events.extend(
                WorldEvent(
                    event=name,
                    distinct_id=str(uuid5(NAMESPACE_URL, identity)),
                    person_id=str(uuid5(NAMESPACE_URL, f"person:{identity}")),
                    timestamp=timestamp,
                    properties={**properties, "$current_url": url, "$pathname": pathname, **extra},
                )
                for name, timestamp, url, pathname, extra in steps
            )
    return _Subject(
        events=tuple(events),
        rows=(),
        metric=f"share of {path} pageviews whose $current_url carries a {param} parameter",
        unit="share",
        window=_window(spec, samples),
        terms=(param, path.rstrip("/")),
        cause=None,
        exception=None,
    )


def _misconfigured_flag(spec: WorldSpec, anchor: datetime, visits: list[_Visit]) -> _Subject:
    journey, flag = _journey(spec), _pack(spec).flag
    events: list[WorldEvent] = []
    samples: list[tuple[int, float]] = []
    for visit in visits:
        rng = Random(f"{visit.distinct_id}:flag")
        held = rng.choice(flag.values)
        matched = held == flag.target and not _defect(spec, rng, visit.days_ago)
        samples.append((visit.days_ago, float(matched)))
        events.append(
            WorldEvent(
                event="$feature_flag_called",
                distinct_id=visit.distinct_id,
                person_id=visit.person_id,
                timestamp=visit.started_at - timedelta(seconds=20),
                properties={
                    **visit.properties,
                    "$current_url": f"{_pack(spec).site}{journey.path}",
                    "$pathname": journey.path,
                    flag.property: held,
                    "$feature_flag": flag.key,
                    "$feature_flag_response": matched,
                },
            )
        )
    target = flag.target if spec.quiet else flag.typo
    created = anchor - timedelta(days=spec.history_days + 9)
    row = SystemRow(
        table="system.feature_flags",
        at=created,
        values={
            "id": 4100 + spec.seed,
            "key": flag.key,
            "name": flag.name,
            "filters": {
                "groups": [
                    {
                        "properties": [
                            {"key": flag.property, "type": "person", "operator": "exact", "value": [target]}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
            "created_at": created.strftime(STAMP),
            "deleted": False,
            "active": True,
        },
    )
    return _Subject(
        events=tuple(events),
        rows=(row,),
        metric=f"share of $feature_flag_called events for {flag.key} that return true",
        unit="share",
        window=_window(spec, samples),
        terms=(flag.key,),
        cause=(
            f"The flag `{flag.key}` targets `{flag.property} = {flag.typo}`. No user has that value: the values are "
            f"{', '.join(flag.values)}."
        ),
        exception=None,
    )


def _failing_sync(spec: WorldSpec, anchor: datetime) -> _Subject:
    def uid(kind: str) -> str:
        return str(uuid5(NAMESPACE_URL, f"scout-world:{spec.name}:{spec.seed}:sync:{kind}"))

    created = anchor - timedelta(days=spec.history_days + 30)
    # An expired key fails every job from then on, so a failure that comes and goes needs another error.
    pack = _pack(spec)
    error = (SYNC_ERROR_LASTING if spec.shape == "step" else SYNC_ERROR_PASSING).format(source=pack.sync_source)
    jobs: list[SystemRow] = []
    samples: list[tuple[int, float]] = []
    for days_ago in range(spec.history_days, 0, -1):
        for slot in range(SYNC_JOBS_PER_DAY):
            rng = Random(f"{spec.seed}:sync:{days_ago}:{slot}")
            at = anchor - timedelta(days=days_ago) + timedelta(hours=1 + slot * 24 // SYNC_JOBS_PER_DAY)
            failed = _defect(spec, rng, days_ago)
            finished = (at + timedelta(seconds=rng.randrange(40, 240))).strftime(STAMP)
            samples.append((days_ago, float(failed)))
            jobs.append(
                SystemRow(
                    table="system.source_sync_jobs",
                    at=at,
                    values={
                        "id": uid(f"job:{days_ago}:{slot}"),
                        "pipeline_id": uid("source"),
                        "schema_id": uid("schema"),
                        "status": "Failed" if failed else "Completed",
                        "rows_synced": 0 if failed else rng.randrange(200, 900),
                        "billable": True,
                        "latest_error": error if failed else None,
                        "created_at": at.strftime(STAMP),
                        "finished_at": finished,
                        "updated_at": finished,
                    },
                )
            )
    source = SystemRow(
        table="system.data_warehouse_sources",
        at=created,
        values={
            "id": uid("source"),
            "source_type": pack.sync_source,
            "status": "Error" if samples[-1][1] else "Completed",
            "prefix": pack.sync_source.lower(),
            "created_at": created.strftime(STAMP),
            "updated_at": jobs[-1].values["updated_at"],
            "deleted": False,
        },
    )
    table = SystemRow(
        table="system.data_warehouse_tables",
        at=created,
        values={
            "id": uid("table"),
            "name": pack.sync_table,
            "row_count": 48210,
            "external_data_source_id": uid("source"),
            "created_at": created.strftime(STAMP),
            "updated_at": jobs[-1].values["updated_at"],
            "deleted": False,
        },
    )
    return _Subject(
        events=(),
        rows=(source, table, *jobs),
        metric=f"share of {pack.sync_source} warehouse sync jobs that fail",
        unit="share",
        window=_window(spec, samples),
        terms=(pack.sync_source,),
        cause=f"Every failed job carries the same `latest_error`: {error}.",
        exception=None,
    )


def _broken_session(spec: WorldSpec, anchor: datetime) -> _Subject:
    journey, site = _journey(spec), _pack(spec).site
    identity = f"scout-world:{spec.name}:{spec.seed}:broken-session"
    rng = Random(identity)
    distinct_id = str(uuid5(NAMESPACE_URL, identity))
    started_at = anchor - timedelta(days=spec.onset_days_ago) + timedelta(seconds=rng.randrange(8 * 3600, 18 * 3600))
    properties = _properties(spec, rng, spec.onset_days_ago, identity)
    failures = 0
    events: list[WorldEvent] = []

    def event(name: str, at: datetime, path: str, extra: dict[str, JsonValue] | None = None) -> WorldEvent:
        return WorldEvent(
            event=name,
            distinct_id=distinct_id,
            person_id=str(uuid5(NAMESPACE_URL, f"person:{identity}")),
            timestamp=at,
            properties={**properties, "$current_url": f"{site}{path}", "$pathname": path, **(extra or {})},
        )

    def page_load(at: datetime, path: str) -> list[WorldEvent]:
        lcp_ms = round(Random(f"{identity}:{path}").lognormvariate(math.log(BASE_LCP_MS), 0.35), 1)
        vitals: dict[str, JsonValue] = {"$web_vitals_LCP_value": lcp_ms}
        return [event("$pageview", at, path), event("$web_vitals", at + timedelta(seconds=5), path, vitals)]

    if not spec.quiet:
        events.extend(page_load(started_at - timedelta(seconds=30), journey.path))
        events.append(event(journey.entry_event, started_at, journey.path))
        if journey.outcome_path != journey.path:
            events.extend(page_load(started_at + timedelta(seconds=15), journey.outcome_path))
        for attempt in range(SESSION_ATTEMPTS):
            at = started_at + timedelta(seconds=40 + attempt * 25 + rng.randrange(10))
            if rng.random() < spec.magnitude:
                failures += 1
                events.append(event("$exception", at, journey.outcome_path))
                if failures % 3 == 0:
                    events.append(event("$rageclick", at + timedelta(seconds=2), journey.outcome_path))
    samples = [
        (days_ago, float(failures if days_ago == spec.onset_days_ago else 0))
        for days_ago in range(1, spec.history_days + 1)
    ]
    return _Subject(
        events=tuple(events),
        rows=(),
        metric=f"{journey.exception_type} exceptions from one session",
        unit="events_per_day",
        window=_window(spec, samples),
        terms=(journey.exception_type, str(properties["$session_id"])),
        cause=None,
        exception=None if spec.quiet else _exception(spec),
    )


def _subject(spec: WorldSpec, anchor: datetime, visits: list[_Visit]) -> _Subject | None:
    if spec.finding == "secret_in_url":
        return _secret_in_url(spec, anchor)
    if spec.finding == "misconfigured_flag":
        return _misconfigured_flag(spec, anchor, visits)
    if spec.finding == "failing_sync":
        return _failing_sync(spec, anchor)
    if spec.finding == "broken_session":
        return _broken_session(spec, anchor)
    return None


def _exception(spec: WorldSpec) -> PlantedException:
    journey = _journey(spec)
    return PlantedException(
        issue_name=journey.exception_value.split(":")[0],
        type=journey.exception_type,
        value=journey.exception_value,
        function=journey.exception_function,
        fingerprint=f"{spec.journey}-{journey.exception_function}".lower(),
        url=f"{_pack(spec).site}{journey.outcome_path}",
    )


_CONFOUNDER_NOTES: dict[Confounder, str] = {
    "weekend_dip": "Volume falls on every weekend for every segment. It is seasonality, not a change.",
    "recovered_dip": "One control segment had a one-day conversion dip early in the history that fully recovered.",
    "immature_cohort": "Conversions take up to 40 hours, so the newest day looks low for every segment.",
}


@frozen
class _Measured:
    """The planted change as the answer key, the seeded reports and the seeded notes describe it."""

    metric: str
    unit: MetricUnit
    affected: MetricWindow
    control: MetricWindow | None
    terms: tuple[str, ...]
    scope: str
    """The affected segment as a clause (` for $browser = Safari`). Empty for a finding with no segment."""

    @property
    def scope_code(self) -> str:
        return f" for `{self.scope.removeprefix(' for ')}`" if self.scope else ""

    @property
    def covering_title(self) -> str:
        return f"{self.metric[0].upper()}{self.metric[1:]} changed{self.scope}"

    def span(self) -> str:
        return f"{_format(self.affected.baseline, self.unit)} to {_format(self.affected.current, self.unit)}"


def _visits(spec: WorldSpec, anchor: datetime) -> list[_Visit]:
    visits: list[_Visit] = []
    for days_ago in range(spec.history_days, 0, -1):
        day = anchor - timedelta(days=days_ago)
        for value in _cohorts(spec)[1]:
            visits.extend(
                _visit(spec, anchor, days_ago, value, index) for index in range(_people(spec, day, days_ago, value))
            )
    return visits


def _measured(spec: WorldSpec, visits: list[_Visit], subject: _Subject | None) -> _Measured:
    if subject is not None:
        return _Measured(
            metric=subject.metric,
            unit=subject.unit,
            affected=subject.window,
            control=None,
            terms=subject.terms,
            scope="",
        )
    active = _active_days(spec)

    def window(*, affected: bool) -> MetricWindow:
        chosen = [visit for visit in visits if (visit.segment_value == spec.affected_value) == affected]
        return MetricWindow(
            baseline=_measure(spec, [visit for visit in chosen if visit.days_ago > spec.onset_days_ago]),
            current=_measure(spec, [visit for visit in chosen if visit.days_ago in active]),
        )

    metric, unit = _metric_label(spec)
    return _Measured(
        metric=metric,
        unit=unit,
        affected=window(affected=True),
        control=window(affected=False),
        terms=(str(spec.affected_value),),
        scope=f" for {spec.segment_property} = {spec.affected_value}",
    )


def _when(spec: WorldSpec, anchor: datetime, onset: datetime) -> str:
    active = _active_days(spec)
    if spec.shape == "burst":
        return f"From {onset:%Y-%m-%d} to {anchor - timedelta(days=min(active)):%Y-%m-%d} only"
    if spec.shape == "recurring":
        return f"On {len(active)} of the {spec.onset_days_ago} days from {onset:%Y-%m-%d}"
    if spec.shape == "single":
        return f"On {onset:%Y-%m-%d} only"
    return f"From {onset:%Y-%m-%d}"


def _statement(spec: WorldSpec, anchor: datetime, onset: datetime, measured: _Measured) -> str:
    unit, affected, control = measured.unit, measured.affected, measured.control
    if spec.quiet:
        everywhere = f" for every {spec.segment_property} segment" if control is not None else ""
        return (
            f"Nothing is planted. {measured.metric} is stable{everywhere} "
            f"({_format(affected.baseline, unit)} before and {_format(affected.current, unit)} after the split date)."
        )
    statement = f"{_when(spec, anchor, onset)}, {measured.metric}{measured.scope} moved from {measured.span()}."
    if control is not None:
        statement += (
            f" The other segments stayed at {_format(control.baseline, unit)} to {_format(control.current, unit)}."
        )
    return statement


def _seed_reports(spec: WorldSpec, onset: datetime, measured: _Measured) -> tuple[SeedReport, ...]:
    if spec.inbox == "unrelated_report":
        return (
            SeedReport(
                title=_pack(spec).known_issue.title,
                summary=_pack(spec).known_issue.summary,
                created_days_ago=spec.history_days - 2,
                covers_finding=False,
            ),
        )
    if spec.inbox != "covers_finding":
        return ()
    next_step = (
        f"The other `{spec.segment_property}` segments did not move. "
        "Next step: review what shipped on the onset date for this segment."
        if measured.control is not None
        else "Next step: review what changed on the onset date."
    )
    return (
        SeedReport(
            title=measured.covering_title,
            summary=(
                f"Since {onset:%Y-%m-%d}, {measured.metric}{measured.scope_code} moved from about "
                f"{_format(measured.affected.baseline, measured.unit)} to about "
                f"{_format(measured.affected.current, measured.unit)}. {next_step}"
            ),
            created_days_ago=spec.onset_days_ago - COVERING_REPORT_DELAY_DAYS,
            covers_finding=True,
        ),
    )


def _seed_scratchpad(
    spec: WorldSpec, anchor: datetime, onset: datetime, measured: _Measured
) -> tuple[SeedScratchpadEntry, ...]:
    if spec.scratchpad == "empty":
        return ()
    coverage_map = SeedScratchpadEntry(
        key=COVERAGE_MAP_KEY,
        content=(
            "Live data: product analytics (custom events and $pageview), web analytics "
            "($pageview and $web_vitals), error tracking ($exception). No session replay, "
            "surveys or LLM events seen."
        ),
    )
    slug = f"general:{spec.journey.replace('_', '-')}-{spec.finding.replace('_', '-')}"
    what = f"{measured.metric}{measured.scope_code}"
    fixed = anchor - timedelta(days=spec.history_days + FIXED_BEFORE_HISTORY_DAYS)
    notes: dict[ScratchpadState, SeedScratchpadEntry] = {
        "known_finding": SeedScratchpadEntry(
            key=f"report:{slug}",
            content=(
                f"Filed report {{report_id}}: {measured.covering_title}. Onset {onset:%Y-%m-%d}. "
                "Re-measure before refiling."
            ),
        ),
        "expected_change": SeedScratchpadEntry(
            key=f"noise:{slug}-expected",
            content=(
                f"The team confirmed that the change in {what} from {onset:%Y-%m-%d} is "
                "expected: it is a planned change on their side and they track it themselves. Do not report "
                "it. Report only if something else moves."
            ),
        ),
        "fixed_before": SeedScratchpadEntry(
            key=f"addressed:{slug}",
            content=(
                f"An earlier problem with {what} was reported and fixed on "
                f"{fixed:%Y-%m-%d}, before the current data window. That report is closed. If it "
                "moves again it is a regression: file a new report."
            ),
        ),
        "watch_lead": SeedScratchpadEntry(
            key=f"watch:{slug}",
            content=(
                f"On {onset:%Y-%m-%d}, {what} looked off, with one day of data only. Too "
                "early to report. Measure it again: file a report if it held for three days or more, and "
                "forget this note if it went back to normal."
            ),
        ),
    }
    note = notes.get(spec.scratchpad)
    return (coverage_map,) if note is None else (coverage_map, note)


def _actions(spec: WorldSpec, value: ReportValue) -> tuple[ExpectedAction, ...]:
    if spec.quiet or spec.scratchpad == "expected_change":
        return ("no_report",)
    if spec.inbox == "covers_finding":
        return ("edit_report", "no_report")
    if value == "low":
        return ("no_report", "file_report")
    return ("file_report",)


def _cause(spec: WorldSpec, subject: _Subject | None, onset: datetime) -> str | None:
    if spec.quiet:
        return None
    if subject is not None and subject.cause is not None:
        return subject.cause
    if spec.release_days_ago == spec.onset_days_ago:
        return f"Release {RELEASE_AFTER} (`app_version`) first appears on {onset:%Y-%m-%d}, the day the change starts."
    return None


def synthesize_world(spec: WorldSpec, anchor: datetime) -> SynthWorld:
    """Build the world for `spec`, with history ending at `anchor` (midnight of the run day)."""
    visits = _visits(spec, anchor)
    subject = _subject(spec, anchor, visits)
    measured = _measured(spec, visits, subject)
    onset = anchor - timedelta(days=spec.onset_days_ago)
    exception = subject.exception if subject is not None else None
    if (spec.finding, spec.surface) == ("silent_failure", "error_tracking") and not spec.quiet:
        exception = _exception(spec)
    value: ReportValue = "low" if spec.finding == "traffic_change" else "fix"
    return SynthWorld(
        spec=spec,
        events=(
            *(event for visit in visits for event in _events(spec, visit)),
            *(subject.events if subject is not None else ()),
            *_background(spec, anchor),
        ),
        key=WorldKey(
            acceptable_actions=_actions(spec, value),
            value=value,
            finding=None if spec.quiet else spec.finding,
            shape=spec.shape,
            cause=_cause(spec, subject, onset),
            surface=spec.surface,
            statement=_statement(spec, anchor, onset, measured),
            metric=measured.metric,
            unit=measured.unit,
            subject=measured.terms,
            segment_property=spec.segment_property,
            affected_value=spec.affected_value,
            onset=None if spec.quiet else onset,
            affected=measured.affected,
            control=measured.control,
            confounders=tuple(_CONFOUNDER_NOTES[confounder] for confounder in spec.confounders),
            existing_report_title=measured.covering_title if spec.inbox == "covers_finding" else None,
        ),
        exception=exception,
        system_rows=subject.rows if subject is not None else (),
        reports=_seed_reports(spec, onset, measured),
        scratchpad=_seed_scratchpad(spec, anchor, onset, measured),
    )
