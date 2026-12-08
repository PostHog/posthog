"""The build-vs-buy cost model behind the `billing-self-build-cost-get` MCP tool.

Every default and formula here comes from `references/self-host-or-build.md` in the
`understanding-billing-usage` skill (products/billing/skills/). Change a figure there first, then here,
and bump MODEL_VERSION so analytics can tell estimates made under different defaults apart.

The module is pure: the view reads the organization's billing and hands it in as `OrgBilling`.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import field, replace
from decimal import Decimal
from typing import Any, Literal, Optional

from posthog.dataclasses import frozen

MODEL_VERSION = "2026-12-08"

# The doc compares month 1 with month 36 and spreads one-off work over 36 months.
HORIZON_MONTHS = 36
OWNERSHIP_FLOOR_FTE = 0.2
REPLAY_BUILD_FLOOR_FTE = 0.5
FLAGS_BUILD_FLOOR_FTE = 0.5

ProductKey = Literal["product_analytics", "session_replay", "feature_flags"]
Option = Literal["build", "self_host"]
ReplaySearch = Literal["two_step", "native"]
FlagNeed = Literal["toggles", "stored_properties", "flag_call_events"]
EngineerLocation = Literal[
    "united_states",
    "canada_uk_australia",
    "western_northern_europe",
    "eastern_europe_latin_america",
    "india_southeast_asia",
]
InputSource = Literal["agent", "organization", "default"]
EngineerCostBasis = Literal["agent_cost", "agent_location", "country", "unknown_location"]

PRODUCT_KEYS: tuple[ProductKey, ...] = ("product_analytics", "session_replay", "feature_flags")
ENGINEER_LOCATIONS: tuple[EngineerLocation, ...] = (
    "united_states",
    "canada_uk_australia",
    "western_northern_europe",
    "eastern_europe_latin_america",
    "india_southeast_asia",
)
FLAG_NEEDS: tuple[FlagNeed, ...] = ("toggles", "stored_properties", "flag_call_events")

# Bill lines each replaced product covers. Identified events (enhanced_persons) and group analytics are
# product analytics add-ons, and mobile recordings bill apart from web recordings.
SCOPE_LINES: dict[ProductKey, tuple[str, ...]] = {
    "product_analytics": ("product_analytics", "enhanced_persons", "group_analytics"),
    "session_replay": ("session_replay", "mobile_replay"),
    "feature_flags": ("feature_flags",),
}
# Lines billed per event. Sampling or dropping events shrinks all of them, and without person processing only
# the first one is left.
EVENT_LINES: tuple[str, ...] = SCOPE_LINES["product_analytics"]
# Lines sampling shrinks. Feature flag requests are not sampled.
SAMPLED_LINES: tuple[str, ...] = (*EVENT_LINES, "session_replay", "mobile_replay")
# Lines whose usage is the product's volume.
VOLUME_LINES: dict[ProductKey, tuple[str, ...]] = {
    "product_analytics": ("product_analytics",),
    "session_replay": ("session_replay", "mobile_replay"),
    "feature_flags": ("feature_flags",),
}
VOLUME_INPUT_NAMES: dict[ProductKey, str] = {
    "product_analytics": "events_per_month",
    "session_replay": "recordings_per_month",
    "feature_flags": "feature_flag_requests_per_month",
}

# An identified event is assumed to need twice the compute of an anonymous one. A planning figure, not a benchmark.
PERSON_PROCESSING_COMPUTE_FACTOR = 2.0
PERSON_PROCESSING_UNPRICED_CAVEAT = (
    "Person processing is on, and its compute is priced at twice an anonymous event. The engineering to build it "
    "is not priced: merging anonymous and identified users and keeping person properties current is the hardest "
    "part of an ingestion pipeline to get right, so this build cost is too low. Ask the team how much extra "
    "headcount and build time it needs, and pass person_processing_extra_fte and person_processing_extra_build_months."
)
PERSON_PROCESSING_PRICED_CAVEAT = (
    "Person processing is on. Its compute is priced at twice an anonymous event, and its engineering uses the "
    "team's own figures."
)
PERSON_PROCESSING_SELF_HOST_CAVEAT = (
    "Person processing is on, and its compute is priced at twice an anonymous event. Headcount does not change, "
    "because PostHog's own code already merges identities."
)
ANNUAL_PLAN_CAVEAT = (
    "The organization is on an annual plan and buys its credits at a discount that the bill does not show, so the "
    "PostHog cost here is too high. Ask the user for the prepaid credit discount and pass prepaid_credit_discount."
)
PERSON_PROCESSING_OFF_CAVEAT = (
    "Priced without person processing on both sides: the build handles anonymous events only, and the PostHog "
    "bill leaves out identified events. Without it there are no per-user funnels or retention, no cohorts, and no "
    "joining anonymous activity to logged-in users."
)


@frozen
class Span:
    """A planning figure as the doc gives it: the low end, the middle and the high end of a range."""

    low: float
    mid: float
    high: float

    def __post_init__(self) -> None:
        if not self.low <= self.mid <= self.high:
            raise ValueError(f"Span out of order: {self.low}, {self.mid}, {self.high}")

    @classmethod
    def exact(cls, value: float) -> Span:
        return cls(low=value, mid=value, high=value)

    @classmethod
    def between(cls, low: float, high: float) -> Span:
        return cls(low=low, mid=(low + high) / 2, high=high)

    def plus(self, other: Span) -> Span:
        return Span(low=self.low + other.low, mid=self.mid + other.mid, high=self.high + other.high)

    def times(self, factor: float) -> Span:
        return Span(low=self.low * factor, mid=self.mid * factor, high=self.high * factor)

    def at_least(self, floor: float) -> Span:
        return Span(low=max(self.low, floor), mid=max(self.mid, floor), high=max(self.high, floor))

    def maximum(self, other: Span) -> Span:
        return Span(low=max(self.low, other.low), mid=max(self.mid, other.mid), high=max(self.high, other.high))


ZERO = Span.exact(0)

# "Engineer cost": all in per year, USD.
ENGINEER_COST_BY_LOCATION: dict[EngineerLocation, Span] = {
    "united_states": Span.exact(250_000),
    "canada_uk_australia": Span.between(150_000, 200_000),
    "western_northern_europe": Span.between(130_000, 180_000),
    "eastern_europe_latin_america": Span.between(85_000, 130_000),
    "india_southeast_asia": Span.between(40_000, 80_000),
}
# Countries that sit plainly inside one row of the doc's "Engineer cost" table. A country outside every row
# is not guessed: the doc asks for the closest match, which the agent picks with the user.
ENGINEER_LOCATION_BY_COUNTRY: dict[str, EngineerLocation] = {
    "US": "united_states",
    **dict.fromkeys(("CA", "GB", "AU"), "canada_uk_australia"),
    **dict.fromkeys(
        ("AT", "BE", "DE", "DK", "FI", "FR", "IE", "IS", "LI", "LU", "NL", "NO", "SE"), "western_northern_europe"
    ),
    **dict.fromkeys(
        (
            *("BG", "CZ", "HU", "MD", "PL", "RO", "RS", "SK", "UA"),
            *("AR", "BO", "BR", "CL", "CO", "CR", "DO", "EC", "GT", "MX", "PA", "PE", "PY", "UY"),
        ),
        "eastern_europe_latin_america",
    ),
    **dict.fromkeys(("IN", "ID", "KH", "LA", "MM", "MY", "PH", "TH", "VN"), "india_southeast_asia"),
}
# With no location, the guide uses the US row.
UNKNOWN_ENGINEER_LOCATION: EngineerLocation = "united_states"

# "Staffing": events per month -> (build FTE, self-host FTE). Between rows, log-log interpolation.
EVENTS_STAFFING: tuple[tuple[float, float, float], ...] = (
    (1e7, OWNERSHIP_FLOOR_FTE, OWNERSHIP_FLOOR_FTE),
    (1e8, 1.0, 0.5),
    (1e9, 2.0, 1.0),
    (1e10, 4.0, 2.0),
)
# "Infrastructure": monthly USD for a production build on ClickHouse Cloud, anonymous events.
EVENTS_INFRA: tuple[tuple[float, float], ...] = ((1e7, 600.0), (1e8, 1_400.0), (1e9, 4_000.0), (1e10, 15_000.0))
# "One-off build cost", in engineer-months.
EVENTS_ONE_OFF: dict[Option, Span] = {"build": Span.between(6, 12), "self_host": Span.between(1, 2)}

# "Session replay defaults": rows at 100k, 1M and 10M recordings. The doc says to use the nearer row.
REPLAY_ROWS = (1e5, 1e6, 1e7)
REPLAY_FTE: dict[str, tuple[Span, Span, Span]] = {
    "self_host": (Span.exact(OWNERSHIP_FLOOR_FTE), Span.between(0.5, 1), Span.between(1, 1.5)),
    "two_step": (Span.exact(REPLAY_BUILD_FLOOR_FTE), Span.between(1, 2), Span.exact(2)),
    "native": (Span.exact(REPLAY_BUILD_FLOOR_FTE), Span.between(2, 3), Span.between(3, 6)),
}
REPLAY_ONE_OFF: dict[str, Span] = {
    "self_host": Span.between(1, 2),
    "two_step": Span.between(8, 16),
    "native": Span.between(15, 28),
}
REPLAY_MOBILE_ONE_OFF_PER_PLATFORM = Span.between(4, 8)
REPLAY_MOBILE_FTE_PER_PLATFORM = Span.between(0.3, 0.5)

# "Feature flags defaults": rows at 10M, 100M and 1B requests, added up per need.
FLAG_ROWS = (1e7, 1e8, 1e9)
FLAG_FTE: dict[FlagNeed, tuple[Span, Span, Span]] = {
    "toggles": (Span.exact(0.5), Span.exact(0.75), Span.between(2, 3)),
    "stored_properties": (Span.between(0.25, 0.5), Span.exact(0.5), Span.exact(1)),
    "flag_call_events": (Span.between(0, 0.05), Span.between(0.1, 0.2), Span.between(0.5, 1)),
}
FLAG_ONE_OFF: dict[FlagNeed, Span] = {
    "toggles": Span.between(4, 6),
    "stored_properties": Span.between(3, 5),
    "flag_call_events": Span.between(1, 2),
}


@frozen
class PriceTier:
    unit_amount_usd: Decimal
    up_to: Optional[int]
    flat_amount_usd: Decimal = Decimal(0)


@frozen
class BilledLine:
    """One product or add-on on the organization's bill this period, as billing projects it.

    `projected_amount_usd` is the line's own amount. On a product it leaves out the product's add-ons, which have
    lines of their own. `limit_usd` is set on products only, because a billing limit caps a product and its
    add-ons together.
    """

    key: str
    projected_usage: Optional[int]
    projected_amount_usd: float
    limit_usd: Optional[int]
    tiers: Optional[tuple[PriceTier, ...]]
    parent_key: Optional[str] = None


@frozen
class OrgBilling:
    lines: Mapping[str, BilledLine]
    # Paid amount over list amount. The comparison uses what they pay, as the doc says.
    discount_factor: float
    # Annual plans pay for usage with credits bought at a discount, which the forecast does not show.
    is_annual_plan: bool = False


@frozen
class EstimateRequest:
    """What the agent passed. None means "not given": the model fills it from the org or the doc."""

    products_replaced: Optional[tuple[ProductKey, ...]] = None
    option: Optional[Option] = None
    events_per_month: Optional[int] = None
    recordings_per_month: Optional[int] = None
    feature_flag_requests_per_month: Optional[int] = None
    retention_months: Optional[int] = None
    engineer_cost_per_year_usd: Optional[float] = None
    engineer_location: Optional[EngineerLocation] = None
    engineer_country: Optional[str] = None
    build_engineer_months: Optional[float] = None
    maintenance_fte: Optional[float] = None
    infra_monthly_usd: Optional[float] = None
    storage_monthly_usd: Optional[float] = None
    replay_search: Optional[ReplaySearch] = None
    mobile_platforms: Optional[int] = None
    flag_needs: Optional[tuple[FlagNeed, ...]] = None
    sampling_rate: Optional[float] = None
    drop_events_share: Optional[float] = None
    events_share_replaced: Optional[float] = None
    person_processing: Optional[bool] = None
    person_processing_extra_fte: Optional[float] = None
    person_processing_extra_build_months: Optional[float] = None
    person_processing_compute_factor: Optional[float] = None
    prepaid_credit_discount: Optional[float] = None


InputValue = float | str | list[str] | dict[str, float] | None


@frozen
class ResolvedInput:
    name: str
    value: InputValue
    source: InputSource
    note: Optional[str] = None


@frozen
class BySalary:
    """A figure at the lowest and at the highest engineer cost in the range. Build time and headcount stay at the
    guide's middle, so salary is the only thing that differs between the two."""

    min_location_salary: float
    max_location_salary: float


def _by_salary(engineer_cost: Span, figure: Callable[[float], float]) -> BySalary:
    return BySalary(
        min_location_salary=_round(figure(engineer_cost.low)), max_location_salary=_round(figure(engineer_cost.high))
    )


@frozen
class LineItem:
    key: str
    label: str
    per: Literal["one_time", "year"]
    cost_usd: BySalary
    basis: str


ReductionStatus = Literal["estimated", "already_applied", "needs_input", "not_estimated"]


@frozen
class ReductionOption:
    key: str
    label: str
    status: ReductionStatus
    monthly_saving_usd: Optional[float]
    note: str


@frozen
class SelfBuildCost:
    engineer_location: Optional[EngineerLocation]
    engineer_cost_basis: EngineerCostBasis
    engineer_cost_per_year_usd: BySalary
    build_engineer_months: float
    maintenance_fte: float
    one_time_usd: BySalary
    yearly_usd: BySalary
    total_over_horizon_usd: BySalary
    line_items: tuple[LineItem, ...]


@frozen
class PostHogCost:
    monthly_usd: float
    monthly_usd_before_discount: float
    yearly_usd: float
    total_over_horizon_usd: float
    lines: Mapping[str, float]
    kept_on_posthog_monthly_usd: float


DEFINITIONS: dict[str, str] = {
    "min_location_salary": "The figure at the lowest engineer cost in self_build.engineer_cost_per_year_usd.",
    "max_location_salary": "The figure at the highest engineer cost in self_build.engineer_cost_per_year_usd. Equal "
    "to min_location_salary when the engineer cost is one figure.",
    "engineer_location": "The row of the guide's engineer cost table the costs use. Null when the agent passed "
    "engineer_cost_per_year_usd.",
    "engineer_cost_basis": "Where the engineer cost came from. agent_cost: the agent passed a cost. agent_location: "
    "the agent passed engineer_location. country: the agent passed engineer_country and it maps to a row. "
    "unknown_location: the location is unknown, so the US row is used. Tell the user, and offer to rerun with "
    "their location.",
    "engineer_cost_by_location": "Every row of the guide's engineer cost table, as yearly all-in cost per engineer. "
    "Use it to show the user how the result moves with location.",
    "build_engineer_months": "Engineer-months to build or set up the alternative: the team's figure, or the middle "
    "of the guide's range.",
    "maintenance_fte": "Ongoing full-time engineers, including on-call, that the self-build cost uses: the team's "
    "figure, or typical_headcount_for_volume, plus person_processing_extra_fte when given.",
    "posthog_current": "What the organization pays PostHog today for the part of the bill the build would replace.",
    "posthog_after_reductions": "The same, with every reduction marked estimated applied.",
    "prepaid_credit_discount": "The discount an annual plan got on its prepaid credits, as a share (0.2 for 20%). "
    "The bill shows usage at the price before it, so the PostHog cost leaves it out unless passed.",
    "kept_on_posthog_monthly_usd": "What stays on the PostHog bill when only part of the events move, from "
    "events_share_replaced. 0 when every event moves.",
    "events_share_replaced": "The share of events the build takes over. The build is sized for that share, and "
    "the rest stays on PostHog, priced on the organization's tiers.",
    "person_processing": "Whether the build processes persons. When on, identified events cost twice the compute "
    "of anonymous ones and the PostHog bill keeps its identified events line. When off, both sides leave persons out.",
    "monthly_left_for_engineers_usd": "The current PostHog bill minus the alternative's infrastructure and its "
    "one-off build cost spread over the horizon. This is what is left each month to pay the engineers who run it. "
    "Below 0, the bill does not cover those costs even before anyone runs it.",
    "monthly_left_for_engineers_after_reductions_usd": "The same, against posthog_after_reductions.",
    "headcount_to_beat_current_bill": "How many full-time engineers monthly_left_for_engineers_usd pays for. The "
    "alternative saves money only if it runs on fewer. Never below 0.",
    "headcount_to_beat_reduced_bill": "The same, against posthog_after_reductions.",
    "headcount_to_beat_current_bill_if_build_is_free": "headcount_to_beat_current_bill with no one-off build cost, "
    "for a user who expects a very fast build.",
    "typical_headcount_for_volume": "The middle of PostHog's build-vs-buy guide's estimate of the ongoing headcount, "
    "including on-call, to run the alternative at this volume. A planning judgement, not a benchmark.",
    "minimum_headcount_to_own_it": "The guide's floor: at least two engineers who know each system, so one can "
    "be away. 0.2 for analytics or any self-host, 0.5 for a replay or flags build, added up across the products.",
    "team_headcount_estimate": "The team's own headcount estimate, when the agent passed maintenance_fte.",
}


@frozen
class Headcount:
    monthly_left_for_engineers_usd: BySalary
    monthly_left_for_engineers_after_reductions_usd: BySalary
    headcount_to_beat_current_bill: BySalary
    headcount_to_beat_reduced_bill: BySalary
    headcount_to_beat_current_bill_if_build_is_free: BySalary
    typical_headcount_for_volume: float
    minimum_headcount_to_own_it: float
    team_headcount_estimate: Optional[float]


@frozen
class Estimate:
    model_version: str
    option: Option
    products_replaced: tuple[ProductKey, ...]
    horizon_months: int
    self_build: SelfBuildCost
    posthog_current: PostHogCost
    posthog_after_reductions: PostHogCost
    reductions: tuple[ReductionOption, ...]
    headcount: Headcount
    engineer_cost_by_location: Mapping[EngineerLocation, BySalary]
    inputs: tuple[ResolvedInput, ...]
    caveats: tuple[str, ...]
    summary: str
    # MCP agents get the response JSON without its schema, so the meanings travel with the numbers.
    definitions: Mapping[str, str] = field(default_factory=lambda: DEFINITIONS)

    @property
    def defaulted_inputs(self) -> list[str]:
        return [i.name for i in self.inputs if i.source == "default"]

    @property
    def org_sourced_inputs(self) -> list[str]:
        return [i.name for i in self.inputs if i.source == "organization"]

    @property
    def agent_supplied_inputs(self) -> list[str]:
        return [i.name for i in self.inputs if i.source == "agent"]


def _to_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _tiers(raw: Any) -> Optional[tuple[PriceTier, ...]]:
    if not raw:
        return None
    return tuple(
        PriceTier(
            unit_amount_usd=Decimal(str(t.get("unit_amount_usd") or "0")),
            up_to=t.get("up_to"),
            flat_amount_usd=Decimal(str(t.get("flat_amount_usd") or "0")),
        )
        for t in raw
    )


def _walk(entries: Iterable[Mapping[str, Any]]) -> Iterable[Mapping[str, Any]]:
    for entry in entries or []:
        yield entry
        yield from entry.get("addons") or []


def org_billing_from_payloads(
    forecast: Mapping[str, Any],
    products: Sequence[Mapping[str, Any]],
    limits: Sequence[Mapping[str, Any]],
    subscription: Optional[Mapping[str, Any]] = None,
) -> OrgBilling:
    """Shape billing's forecast, product catalog, limits and subscription reads into the lines the model prices.

    The tiers are the organization's current price schedule from billing, so no price is hardcoded here.
    """
    tiers_by_key = {entry["key"]: _tiers(entry.get("tiers")) for entry in _walk(products) if entry.get("key")}
    limit_by_key = {entry["key"]: entry.get("limit_usd") for entry in limits or [] if entry.get("key")}
    lines: dict[str, BilledLine] = {}
    for product in forecast.get("products") or []:
        key = product.get("key")
        if not key:
            continue
        addons = [addon for addon in product.get("addons") or [] if addon.get("key")]
        for addon in addons:
            lines[addon["key"]] = BilledLine(
                key=addon["key"],
                projected_usage=addon.get("projected_usage"),
                projected_amount_usd=_to_float(addon.get("projected_amount_usd")) or 0.0,
                limit_usd=None,
                tiers=tiers_by_key.get(addon["key"]),
                parent_key=key,
            )
        # Billing's amount on a product already includes its add-ons. Without this subtraction, every add-on
        # is counted twice: once in the product's line and once in its own.
        addons_amount = sum(lines[addon["key"]].projected_amount_usd for addon in addons)
        lines[key] = BilledLine(
            key=key,
            projected_usage=product.get("projected_usage"),
            projected_amount_usd=max((_to_float(product.get("projected_amount_usd")) or 0.0) - addons_amount, 0.0),
            limit_usd=limit_by_key.get(key),
            tiers=tiers_by_key.get(key),
        )
    total = _to_float(forecast.get("projected_total_amount_usd"))
    after_discount = _to_float(forecast.get("projected_total_amount_usd_after_discount"))
    discount_factor = after_discount / total if total and after_discount is not None else 1.0
    return OrgBilling(
        lines=lines,
        discount_factor=min(max(discount_factor, 0.0), 1.0),
        is_annual_plan=bool((subscription or {}).get("is_annual_plan_customer")),
    )


def tiered_cost(units: float, tiers: Sequence[PriceTier]) -> float:
    """Cost of `units` on a graduated schedule, the way billing's compute_explicit_cost works it out."""
    cost = Decimal(0)
    counted = Decimal(0)
    target = Decimal(str(max(units, 0)))
    for tier in tiers:
        cap = target if tier.up_to is None else min(target, Decimal(tier.up_to))
        in_tier = cap - counted
        if in_tier > 0:
            cost += in_tier * tier.unit_amount_usd + tier.flat_amount_usd
            counted += in_tier
        if counted >= target:
            break
    return float(cost)


def _reprice(line: BilledLine, amount: float, from_units: float, to_units: float) -> float:
    """The line's amount after its usage goes from `from_units` to `to_units`. With tiers it saves what
    the units dropped would have cost at their tiers. Without, it scales linearly."""
    if from_units <= 0:
        return amount
    if line.tiers:
        saving = tiered_cost(from_units, line.tiers) - tiered_cost(to_units, line.tiers)
        return max(amount - saving, 0.0)
    return amount * (to_units / from_units)


def _loglog(volume: float, points: Sequence[tuple[float, float]]) -> float:
    """Interpolate on log-log axes. Below the first point use the first value. Above the last, carry the
    last segment's slope on."""
    if volume <= points[0][0]:
        return points[0][1]
    lo, hi = points[-2], points[-1]
    for left, right in zip(points, points[1:]):
        if volume <= right[0]:
            lo, hi = left, right
            break
    slope = math.log(hi[1] / lo[1]) / math.log(hi[0] / lo[0])
    return lo[1] * (volume / lo[0]) ** slope


def _nearest_row(volume: float, rows: Sequence[float]) -> int:
    if volume <= 0:
        return 0
    return min(range(len(rows)), key=lambda i: abs(math.log10(volume) - math.log10(rows[i])))


@frozen
class _ProductDefaults:
    fte: Span
    one_off_engineer_months: Span
    infra_monthly_usd: Optional[float]
    floor_fte: float
    notes: tuple[str, ...]


def _events_defaults(volume: float, option: Option) -> _ProductDefaults:
    column = 1 if option == "build" else 2
    fte = _loglog(volume, [(row[0], row[column]) for row in EVENTS_STAFFING])
    notes = []
    if volume > EVENTS_STAFFING[-1][0]:
        notes.append("Events above 10B a month: staffing and infrastructure carry the 1B-10B trend on, as a minimum.")
    return _ProductDefaults(
        fte=Span.exact(max(fte, OWNERSHIP_FLOOR_FTE)),
        one_off_engineer_months=EVENTS_ONE_OFF[option],
        infra_monthly_usd=_loglog(volume, EVENTS_INFRA),
        floor_fte=OWNERSHIP_FLOOR_FTE,
        notes=tuple(notes),
    )


def _replay_defaults(volume: float, option: Option, search: ReplaySearch, mobile_platforms: int) -> _ProductDefaults:
    column = "self_host" if option == "self_host" else search
    row = _nearest_row(volume, REPLAY_ROWS)
    notes = [f"Session replay staffing uses the {int(REPLAY_ROWS[row]):,} recordings row, the nearer one."]
    if volume > REPLAY_ROWS[-1]:
        notes.append("Above 10M recordings the real headcount is higher than the 10M row.")
    floor = OWNERSHIP_FLOOR_FTE if option == "self_host" else REPLAY_BUILD_FLOOR_FTE
    fte = REPLAY_FTE[column][row].at_least(floor)
    one_off = REPLAY_ONE_OFF[column]
    if option == "build" and mobile_platforms:
        fte = fte.plus(REPLAY_MOBILE_FTE_PER_PLATFORM.times(mobile_platforms))
        one_off = one_off.plus(REPLAY_MOBILE_ONE_OFF_PER_PLATFORM.times(mobile_platforms))
    return _ProductDefaults(
        fte=fte, one_off_engineer_months=one_off, infra_monthly_usd=None, floor_fte=floor, notes=tuple(notes)
    )


def _flags_defaults(volume: float, option: Option, needs: Sequence[FlagNeed]) -> _ProductDefaults:
    if option == "self_host":
        return _ProductDefaults(
            fte=Span.exact(OWNERSHIP_FLOOR_FTE),
            one_off_engineer_months=ZERO,
            infra_monthly_usd=None,
            floor_fte=OWNERSHIP_FLOOR_FTE,
            notes=("The doc has no self-host figures for feature flags, so only the 0.2 FTE ownership floor is used.",),
        )
    row = _nearest_row(max(volume, FLAG_ROWS[0]), FLAG_ROWS)
    fte, one_off = ZERO, ZERO
    ordered: list[FlagNeed] = ["toggles", *[n for n in needs if n != "toggles"]]
    for need in ordered:
        fte = fte.plus(FLAG_FTE[need][row])
        one_off = one_off.plus(FLAG_ONE_OFF[need])
    return _ProductDefaults(
        fte=fte.at_least(FLAGS_BUILD_FLOOR_FTE),
        one_off_engineer_months=one_off,
        infra_monthly_usd=None,
        floor_fte=FLAGS_BUILD_FLOOR_FTE,
        notes=(
            f"Feature flag staffing uses the {int(FLAG_ROWS[row]):,} requests row, the nearer one.",
            "The flag build figures are probably too low: each extra SDK and experiments add to them.",
        ),
    )


def _round(value: float) -> float:
    return round(value, 2)


class _InputLog:
    def __init__(self) -> None:
        self.inputs: list[ResolvedInput] = []

    def resolve(
        self, name: str, given: Any, fallback: Any, fallback_source: InputSource, note: Optional[str] = None
    ) -> Any:
        if given is not None:
            self.inputs.append(ResolvedInput(name=name, value=_loggable(given), source="agent"))
            return given
        self.inputs.append(ResolvedInput(name=name, value=_loggable(fallback), source=fallback_source, note=note))
        return fallback


def _loggable(value: Any) -> InputValue:
    return list(value) if isinstance(value, tuple) else value


def _billed_usage(billing: OrgBilling, product: ProductKey) -> Optional[float]:
    billed = [billing.lines[k].projected_usage for k in VOLUME_LINES[product] if k in billing.lines]
    known = [u for u in billed if u is not None]
    return sum(known) if known else None


def _resolve_volume(log: _InputLog, request: EstimateRequest, billing: OrgBilling, product: ProductKey) -> float:
    name = VOLUME_INPUT_NAMES[product]
    given = getattr(request, name)
    if given is not None:
        return float(log.resolve(name, given, None, "agent"))
    billed = _billed_usage(billing, product)
    if billed is None:
        return float(log.resolve(name, None, 0, "default", "No usage on the bill, so the floor is used."))
    return float(log.resolve(name, None, billed, "organization", "Projected usage for the current billing period."))


def _resolve_products(log: _InputLog, request: EstimateRequest, billing: OrgBilling) -> tuple[ProductKey, ...]:
    if request.products_replaced is not None:
        return tuple(dict.fromkeys(log.resolve("products_replaced", request.products_replaced, None, "agent")))
    billed = tuple(
        product
        for product in PRODUCT_KEYS
        if any(billing.lines[k].projected_amount_usd > 0 for k in SCOPE_LINES[product] if k in billing.lines)
    )
    if billed:
        return tuple(
            log.resolve(
                "products_replaced",
                None,
                billed,
                "organization",
                "The products with spend on the current bill. Pass products_replaced to narrow the scope.",
            )
        )
    return tuple(log.resolve("products_replaced", None, ("product_analytics",), "default", "No spend on the bill."))


def _salary_range(cost: Span) -> dict[str, float]:
    return {"min_location_salary": cost.low, "max_location_salary": cost.high}


@frozen
class _EngineerCost:
    cost: Span
    location: Optional[EngineerLocation]
    basis: EngineerCostBasis


def _resolve_engineer_cost(log: _InputLog, request: EstimateRequest) -> _EngineerCost:
    if request.engineer_cost_per_year_usd is not None:
        cost = Span.exact(log.resolve("engineer_cost_per_year_usd", request.engineer_cost_per_year_usd, None, "agent"))
        log.resolve("engineer_location", request.engineer_location, None, "default", "Not used: the agent gave a cost.")
        return _EngineerCost(cost=cost, location=None, basis="agent_cost")
    if request.engineer_location is not None:
        location: EngineerLocation = log.resolve("engineer_location", request.engineer_location, None, "agent")
        basis: EngineerCostBasis = "agent_location"
    else:
        country = request.engineer_country.upper() if request.engineer_country else None
        mapped = ENGINEER_LOCATION_BY_COUNTRY.get(country) if country else None
        if country is not None:
            log.resolve("engineer_country", country, None, "agent")
        if mapped is not None:
            location = log.resolve("engineer_location", None, mapped, "default", f"The doc's row for {country}.")
            basis = "country"
        else:
            reason = f"{country} is in no row of the doc's table" if country else "Unknown"
            location = log.resolve(
                "engineer_location",
                None,
                UNKNOWN_ENGINEER_LOCATION,
                "default",
                f"{reason}, so the US row is used. Ask the user where the engineers are, and pass engineer_location "
                "with the closest row.",
            )
            basis = "unknown_location"
    cost = ENGINEER_COST_BY_LOCATION[location]
    log.resolve("engineer_cost_per_year_usd", None, _salary_range(cost), "default", "The doc's range for the location.")
    return _EngineerCost(cost=cost, location=location, basis=basis)


@frozen
class _PersonProcessing:
    identified_share: float
    extra_fte: Optional[float]
    extra_build_months: Optional[float]


_NO_PERSON_PROCESSING = _PersonProcessing(identified_share=0.0, extra_fte=None, extra_build_months=None)


def _billed_identified_share(billing: OrgBilling) -> float:
    identified, events = billing.lines.get("enhanced_persons"), billing.lines.get("product_analytics")
    if identified is None or events is None or not identified.projected_usage or not events.projected_usage:
        return 0.0
    return min(identified.projected_usage / events.projected_usage, 1.0)


def _resolve_person_processing(
    log: _InputLog, request: EstimateRequest, billing: OrgBilling, products: Sequence[ProductKey], option: Option
) -> _PersonProcessing:
    if "product_analytics" not in products:
        return _NO_PERSON_PROCESSING
    billed = _billed_identified_share(billing)
    if request.person_processing is None:
        share = billed
        note = (
            f"{billed:.0%} of events are identified on the current bill, so person processing is priced for them. "
            "Ask the user whether the build needs it."
            if billed
            else "No identified events on the current bill, so every event is priced as anonymous."
        )
        log.inputs.append(ResolvedInput(name="person_processing", value=bool(billed), source="organization", note=note))
    elif request.person_processing:
        share = billed or 1.0
        note = (
            f"Priced for the {billed:.0%} of events identified on the current bill."
            if billed
            else "The bill has no identified events, so every event is priced as identified."
        )
        log.inputs.append(ResolvedInput(name="person_processing", value=True, source="agent", note=note))
    else:
        share = 0.0
        log.inputs.append(
            ResolvedInput(
                name="person_processing",
                value=False,
                source="agent",
                note="The PostHog bill leaves out identified events too, so both sides compare anonymous events.",
            )
        )
    if not share:
        return _NO_PERSON_PROCESSING
    if option == "self_host":
        return _PersonProcessing(identified_share=share, extra_fte=None, extra_build_months=None)
    not_priced = "Not priced: the guide has no default. Ask the team."
    return _PersonProcessing(
        identified_share=share,
        extra_fte=log.resolve(
            "person_processing_extra_fte", request.person_processing_extra_fte, None, "default", not_priced
        ),
        extra_build_months=log.resolve(
            "person_processing_extra_build_months",
            request.person_processing_extra_build_months,
            None,
            "default",
            not_priced,
        ),
    )


def _resolve_events_share(log: _InputLog, request: EstimateRequest, products: Sequence[ProductKey]) -> float:
    if "product_analytics" not in products:
        return 1.0
    return float(
        log.resolve(
            "events_share_replaced", request.events_share_replaced, 1.0, "default", "Every event moves to the build."
        )
    )


def _with_person_processing_staff(staffing: _Staffing, person_processing: _PersonProcessing) -> _Staffing:
    return replace(
        staffing,
        fte=staffing.fte.plus(Span.exact(person_processing.extra_fte or 0)),
        one_off_engineer_months=staffing.one_off_engineer_months.plus(
            Span.exact(person_processing.extra_build_months or 0)
        ),
    )


def _product_defaults(
    log: _InputLog,
    request: EstimateRequest,
    products: Sequence[ProductKey],
    volumes: Mapping[ProductKey, float],
    option: Option,
) -> dict[ProductKey, _ProductDefaults]:
    per_product: dict[ProductKey, _ProductDefaults] = {}
    if "product_analytics" in products:
        per_product["product_analytics"] = _events_defaults(volumes["product_analytics"], option)
    if "session_replay" in products:
        search = log.resolve("replay_search", request.replay_search, "two_step", "default")
        mobile_platforms = log.resolve("mobile_platforms", request.mobile_platforms, 0, "default")
        per_product["session_replay"] = _replay_defaults(volumes["session_replay"], option, search, mobile_platforms)
    if "feature_flags" in products:
        needs = tuple(log.resolve("flag_needs", request.flag_needs, ("toggles",), "default"))
        per_product["feature_flags"] = _flags_defaults(volumes["feature_flags"], option, needs)
    return {product: per_product[product] for product in products}


@frozen
class _Staffing:
    fte: Span
    one_off_engineer_months: Span
    floor_fte: float


def _combine(per_product: Mapping[ProductKey, _ProductDefaults], option: Option) -> _Staffing:
    """Building replaces each product with its own system, so the figures add up. Self-hosting runs one PostHog
    stack, so the largest product's figures stand for it."""
    defaults = list(per_product.values())
    if option == "build":
        fte, one_off = ZERO, ZERO
        for d in defaults:
            fte, one_off = fte.plus(d.fte), one_off.plus(d.one_off_engineer_months)
        return _Staffing(fte=fte, one_off_engineer_months=one_off, floor_fte=sum(d.floor_fte for d in defaults))
    fte, one_off = ZERO, ZERO
    for d in defaults:
        fte, one_off = fte.maximum(d.fte), one_off.maximum(d.one_off_engineer_months)
    return _Staffing(
        fte=fte, one_off_engineer_months=one_off, floor_fte=max((d.floor_fte for d in defaults), default=0.0)
    )


def _middle_of(span: Span, what: str) -> str:
    if span.low == span.high:
        return f"{what}."
    return f"{what}: the middle of the range {_round(span.low):g}-{_round(span.high):g}."


def _resolve_staffing(log: _InputLog, request: EstimateRequest, defaults: _Staffing) -> _Staffing:
    if request.maintenance_fte is not None:
        fte = Span.exact(log.resolve("maintenance_fte", request.maintenance_fte, None, "agent"))
    else:
        fte = defaults.fte
        log.resolve(
            "maintenance_fte",
            None,
            _round(fte.mid),
            "default",
            _middle_of(fte, "Doc staffing default"),
        )
    if request.build_engineer_months is not None:
        one_off = Span.exact(log.resolve("build_engineer_months", request.build_engineer_months, None, "agent"))
    else:
        one_off = defaults.one_off_engineer_months
        log.resolve(
            "build_engineer_months",
            None,
            one_off.mid,
            "default",
            f"{_middle_of(one_off, 'Doc one-off default')} Migration work is extra and unpriced.",
        )
    return _Staffing(fte=fte, one_off_engineer_months=one_off, floor_fte=defaults.floor_fte)


def _resolve_infra(
    log: _InputLog,
    request: EstimateRequest,
    per_product: Mapping[ProductKey, _ProductDefaults],
    identified_share: float,
) -> float:
    if request.infra_monthly_usd is not None:
        return float(log.resolve("infra_monthly_usd", request.infra_monthly_usd, None, "agent"))
    analytics = per_product.get("product_analytics")
    if analytics is not None and analytics.infra_monthly_usd is not None:
        note = "Doc default for a production ClickHouse Cloud build, anonymous events, interpolated by volume."
        compute_factor = 1.0
        if identified_share:
            compute_factor = float(
                log.resolve(
                    "person_processing_compute_factor",
                    request.person_processing_compute_factor,
                    PERSON_PROCESSING_COMPUTE_FACTOR,
                    "default",
                    "Planning figure: an event with person processing needs twice the compute.",
                )
            )
            note += f" Scaled {compute_factor:g}x for the {identified_share:.0%} of events with person processing."
        factor = 1 + (compute_factor - 1) * identified_share
        return float(
            log.resolve("infra_monthly_usd", None, _round(analytics.infra_monthly_usd * factor), "default", note)
        )
    return float(log.resolve("infra_monthly_usd", None, 0, "default", "No doc default for this product."))


def _self_build_cost(staffing: _Staffing, engineer: _EngineerCost, infra: float, storage: float) -> SelfBuildCost:
    engineer_cost = engineer.cost
    months, fte = staffing.one_off_engineer_months.mid, staffing.fte.mid
    line_items = [
        LineItem(
            key="build_engineering",
            label="Engineering to build or set up",
            per="one_time",
            cost_usd=_by_salary(engineer_cost, lambda cost: months * cost / 12),
            basis="build_engineer_months x engineer_cost_per_year_usd / 12",
        ),
        LineItem(
            key="ongoing_engineering",
            label="Running, on-call and maintenance headcount",
            per="year",
            cost_usd=_by_salary(engineer_cost, lambda cost: fte * cost),
            basis="maintenance_fte x engineer_cost_per_year_usd",
        ),
        LineItem(
            key="infrastructure",
            label="Infrastructure",
            per="year",
            cost_usd=_by_salary(engineer_cost, lambda cost: infra * 12),
            basis="infra_monthly_usd x 12",
        ),
    ]
    if storage:
        line_items.append(
            LineItem(
                key="storage",
                label="Storage",
                per="year",
                cost_usd=_by_salary(engineer_cost, lambda cost: storage * 12),
                basis="storage_monthly_usd x 12",
            )
        )

    def one_time(cost: float) -> float:
        return months * cost / 12

    def yearly(cost: float) -> float:
        return fte * cost + (infra + storage) * 12

    return SelfBuildCost(
        engineer_location=engineer.location,
        engineer_cost_basis=engineer.basis,
        engineer_cost_per_year_usd=_by_salary(engineer_cost, lambda cost: cost),
        build_engineer_months=_round(months),
        maintenance_fte=_round(fte),
        one_time_usd=_by_salary(engineer_cost, one_time),
        yearly_usd=_by_salary(engineer_cost, yearly),
        total_over_horizon_usd=_by_salary(
            engineer_cost, lambda cost: one_time(cost) + yearly(cost) * HORIZON_MONTHS / 12
        ),
        line_items=tuple(line_items),
    )


class _Reductions:
    """Applies the reductions in order, so each saving is measured on the bill the earlier ones left."""

    def __init__(self, scope: Sequence[BilledLine], discount: float) -> None:
        self.lines = {line.key: line for line in scope}
        self.current = {line.key: line.projected_amount_usd for line in scope}
        self.reduced = dict(self.current)
        self.current_units = {line.key: float(line.projected_usage or 0) for line in scope}
        self.reduced_units = dict(self.current_units)
        self.discount = discount
        self.options: list[ReductionOption] = []

    def apply(self, key: str, label: str, status: ReductionStatus, note: str, new_amounts: Mapping[str, float]) -> None:
        before = sum(self.reduced.values())
        self.reduced.update(new_amounts)
        saving = (before - sum(self.reduced.values())) * self.discount
        self.options.append(
            ReductionOption(key=key, label=label, status=status, monthly_saving_usd=_round(saving), note=note)
        )

    def unpriced(self, key: str, label: str, status: ReductionStatus, note: str) -> None:
        self.options.append(ReductionOption(key=key, label=label, status=status, monthly_saving_usd=None, note=note))


_SAMPLING_LABEL = "Sample events and recordings"
_DROP_LABEL = "Stop sending events nobody uses"
_LIMIT_LABEL = "Billing limits"


def _keep(r: _Reductions, keys: Sequence[str], kept_share: float) -> dict[str, float]:
    amounts = {}
    for key in keys:
        units = r.reduced_units[key]
        if units > 0:
            amounts[key] = _reprice(r.lines[key], r.reduced[key], units, units * kept_share)
        else:
            amounts[key] = r.reduced[key] * kept_share
        r.reduced_units[key] = units * kept_share
    return amounts


def _sampling(r: _Reductions, sampling: Optional[float]) -> None:
    keys = [key for key in SAMPLED_LINES if key in r.lines]
    if not keys:
        return
    if sampling is None:
        r.unpriced(
            "sampling",
            _SAMPLING_LABEL,
            "needs_input",
            "Pass sampling_rate (the share kept) to price this on the organization's tiers.",
        )
        return
    r.apply(
        "sampling",
        _SAMPLING_LABEL,
        "estimated",
        f"Keeps {sampling:.0%} of events and recordings, priced on your tiers.",
        _keep(r, keys, sampling),
    )


def _drop_unused(r: _Reductions, drop_share: Optional[float]) -> None:
    keys = [key for key in EVENT_LINES if key in r.lines]
    if "product_analytics" not in keys:
        return
    if drop_share is None:
        r.unpriced(
            "drop_unused_events",
            _DROP_LABEL,
            "needs_input",
            "Pass drop_events_share after finding unused events with billing-usage-get and event definitions.",
        )
        return
    r.apply(
        "drop_unused_events",
        _DROP_LABEL,
        "estimated",
        f"Drops {drop_share:.0%} of events, priced on your tiers.",
        _keep(r, keys, 1 - drop_share),
    )


def _replaced_part(
    r: _Reductions, amounts: Mapping[str, float], units: Mapping[str, float], share: float
) -> dict[str, float]:
    """The part of each analytics line the build takes over. The events left behind keep the cheapest per-unit
    tiers, so moving a share of events saves less than that share of the line."""
    replaced = dict(amounts)
    if share >= 1:
        return replaced
    for key in EVENT_LINES:
        if key not in replaced:
            continue
        if units[key] > 0:
            kept = _reprice(r.lines[key], replaced[key], units[key], units[key] * (1 - share))
        else:
            kept = replaced[key] * (1 - share)
        replaced[key] -= kept
    return replaced


def _billing_limit(r: _Reductions, scope: Sequence[BilledLine], billing: OrgBilling) -> None:
    capped: dict[str, float] = {}
    for parent_key in dict.fromkeys(line.parent_key or line.key for line in scope):
        parent = billing.lines.get(parent_key)
        if parent is None or parent.limit_usd is None:
            continue
        group = [line for line in billing.lines.values() if parent_key in (line.key, line.parent_key)]
        # A limit caps a product and all of its add-ons together, including add-ons outside the scope. The
        # capped amount is shared across the group in proportion to each line's amount.
        group_amount = sum(
            r.reduced[line.key] if line.key in r.reduced else line.projected_amount_usd for line in group
        )
        share_kept = min(float(parent.limit_usd) / group_amount, 1.0) if group_amount > 0 else 1.0
        capped.update({line.key: r.reduced[line.key] * share_kept for line in group if line.key in r.reduced})
    if capped:
        r.apply(
            "billing_limit",
            _LIMIT_LABEL,
            "already_applied",
            "Limits are already set. A limit caps a product and its add-ons together. Past a limit, data stops "
            "being ingested, which a build would keep.",
            capped,
        )
    elif scope:
        r.unpriced(
            "billing_limit",
            _LIMIT_LABEL,
            "not_estimated",
            "No limit is set. A limit caps spend at the amount chosen, and data past it stops being ingested.",
        )


def _reductions(
    log: _InputLog,
    request: EstimateRequest,
    billing: OrgBilling,
    products: Sequence[ProductKey],
    person_processing: _PersonProcessing,
    discount: float,
) -> _Reductions:
    left_out = set() if person_processing.identified_share else set(EVENT_LINES) - {"product_analytics"}
    scope = [billing.lines[k] for p in products for k in SCOPE_LINES[p] if k in billing.lines and k not in left_out]
    r = _Reductions(scope, discount)
    sampling = log.resolve(
        "sampling_rate", request.sampling_rate, None, "default", "Share of events or recordings kept. Not applied."
    )
    drop_share = log.resolve(
        "drop_events_share", request.drop_events_share, None, "default", "Share of events dropped. Not applied."
    )
    _sampling(r, sampling)
    _drop_unused(r, drop_share)
    _billing_limit(r, scope, billing)
    if "feature_flags" in products:
        r.unpriced(
            "flags_local_evaluation",
            "Local evaluation, a shared cache, bootstrapping and fewer client-side requests",
            "not_estimated",
            "Read the feature flags cutting-costs page: the saving depends on SDK version and poll interval.",
        )
    return r


def _resolve_discount(log: _InputLog, request: EstimateRequest, billing: OrgBilling) -> float:
    """Paid amount over list amount: the bill's own discount, then the annual plan's prepaid credit discount."""
    note = (
        "Annual plan: the bill shows usage before the prepaid credit discount. Ask for it and pass it."
        if billing.is_annual_plan
        else None
    )
    prepaid = log.resolve("prepaid_credit_discount", request.prepaid_credit_discount, 0.0, "default", note)
    return billing.discount_factor * (1 - prepaid)


def _posthog_cost(amounts: Mapping[str, float], discount: float, kept: float = 0.0) -> PostHogCost:
    list_total = sum(amounts.values())
    monthly = list_total * discount
    return PostHogCost(
        monthly_usd=_round(monthly),
        monthly_usd_before_discount=_round(list_total),
        yearly_usd=_round(monthly * 12),
        total_over_horizon_usd=_round(monthly * HORIZON_MONTHS),
        lines={key: _round(value * discount) for key, value in amounts.items()},
        kept_on_posthog_monthly_usd=_round(kept * discount),
    )


def _left_for_engineers(monthly_spend: float, one_off_months: float, running_monthly_usd: float, cost: float) -> float:
    return monthly_spend - running_monthly_usd - one_off_months * cost / 12 / HORIZON_MONTHS


def _headcount(
    monthly_spend: float, staffing: _Staffing, engineer_cost: Span, running_monthly_usd: float, include_one_off: bool
) -> BySalary:
    """The doc's "Break-even headcount", stopped at 0."""
    months = staffing.one_off_engineer_months.mid if include_one_off else 0.0
    return _by_salary(
        engineer_cost,
        lambda cost: max(_left_for_engineers(monthly_spend, months, running_monthly_usd, cost) / (cost / 12), 0.0),
    )


def _person_processing_caveat(person_processing: _PersonProcessing, option: Option) -> str:
    if not person_processing.identified_share:
        return PERSON_PROCESSING_OFF_CAVEAT
    if option == "self_host":
        return PERSON_PROCESSING_SELF_HOST_CAVEAT
    if person_processing.extra_fte is None and person_processing.extra_build_months is None:
        return PERSON_PROCESSING_UNPRICED_CAVEAT
    return PERSON_PROCESSING_PRICED_CAVEAT


def _caveats(
    products: Sequence[ProductKey],
    option: Option,
    request: EstimateRequest,
    per_product: Mapping[ProductKey, _ProductDefaults],
    person_processing: _PersonProcessing,
    billing: OrgBilling,
) -> tuple[str, ...]:
    caveats: list[str] = (
        [_person_processing_caveat(person_processing, option)] if "product_analytics" in products else []
    )
    if billing.is_annual_plan and request.prepaid_credit_discount is None:
        caveats.append(ANNUAL_PLAN_CAVEAT)
    for defaults in per_product.values():
        caveats.extend(defaults.notes)
    if option == "self_host" and len(products) > 1:
        caveats.append("Self-hosting runs one PostHog stack, so headcount uses the largest product's figure.")
    if any(p != "product_analytics" for p in products) and request.infra_monthly_usd is None:
        caveats.append(
            "Session replay and feature flags have no infrastructure default, so the build cost counts people only "
            "for them. The real cost is higher and the real break-even headcount is lower."
        )
    caveats.append(
        "Staffing, one-off and infrastructure defaults are planning judgements from PostHog's build-vs-buy guide, "
        "not quotes or benchmarks. Replace them with the team's own figures where it has them."
    )
    caveats.append(
        "Not priced: migration, follow-on feature requests, people leaving, and what the engineers would otherwise build."
    )
    return tuple(dict.fromkeys(caveats))


def estimate(request: EstimateRequest, billing: OrgBilling) -> Estimate:
    log = _InputLog()
    products = _resolve_products(log, request, billing)
    option: Option = log.resolve("option", request.option, "build", "default")
    volumes = {product: _resolve_volume(log, request, billing, product) for product in products}
    events_share = _resolve_events_share(log, request, products)
    person_processing = _resolve_person_processing(log, request, billing, products, option)
    built_volumes = {
        product: volume * events_share if product == "product_analytics" else volume
        for product, volume in volumes.items()
    }
    log.resolve(
        "retention_months",
        request.retention_months,
        None,
        "default",
        "Not priced: the doc has no retention-driven storage cost. Pass storage_monthly_usd to price storage.",
    )
    engineer = _resolve_engineer_cost(log, request)
    engineer_cost = engineer.cost
    per_product = _product_defaults(log, request, products, built_volumes, option)
    typical = _combine(per_product, option)
    staffing = _with_person_processing_staff(_resolve_staffing(log, request, typical), person_processing)
    infra = _resolve_infra(log, request, per_product, person_processing.identified_share)
    storage = float(
        log.resolve("storage_monthly_usd", request.storage_monthly_usd, 0, "default", "Counted inside infrastructure.")
    )
    discount = _resolve_discount(log, request, billing)
    reductions = _reductions(log, request, billing, products, person_processing, discount)
    current_part = _replaced_part(reductions, reductions.current, reductions.current_units, events_share)
    after_part = _replaced_part(reductions, reductions.reduced, reductions.reduced_units, events_share)
    current = _posthog_cost(current_part, discount, sum(reductions.current.values()) - sum(current_part.values()))
    after = _posthog_cost(after_part, discount, sum(reductions.reduced.values()) - sum(after_part.values()))

    running = infra + storage
    months = staffing.one_off_engineer_months.mid
    headcount = Headcount(
        monthly_left_for_engineers_usd=_by_salary(
            engineer_cost, lambda cost: _left_for_engineers(current.monthly_usd, months, running, cost)
        ),
        monthly_left_for_engineers_after_reductions_usd=_by_salary(
            engineer_cost, lambda cost: _left_for_engineers(after.monthly_usd, months, running, cost)
        ),
        headcount_to_beat_current_bill=_headcount(current.monthly_usd, staffing, engineer_cost, running, True),
        headcount_to_beat_reduced_bill=_headcount(after.monthly_usd, staffing, engineer_cost, running, True),
        headcount_to_beat_current_bill_if_build_is_free=_headcount(
            current.monthly_usd, staffing, engineer_cost, running, False
        ),
        typical_headcount_for_volume=_round(typical.fte.mid),
        minimum_headcount_to_own_it=_round(staffing.floor_fte),
        team_headcount_estimate=request.maintenance_fte,
    )
    return _with_summary(
        Estimate(
            model_version=MODEL_VERSION,
            option=option,
            products_replaced=products,
            horizon_months=HORIZON_MONTHS,
            self_build=_self_build_cost(staffing, engineer, infra, storage),
            posthog_current=current,
            posthog_after_reductions=after,
            reductions=tuple(reductions.options),
            headcount=headcount,
            engineer_cost_by_location={
                location: _by_salary(cost, lambda value: value) for location, cost in ENGINEER_COST_BY_LOCATION.items()
            },
            inputs=tuple(log.inputs),
            caveats=_caveats(products, option, request, per_product, person_processing, billing),
            summary="",
        )
    )


_COST_DRIVING_INPUTS = (
    "engineer_cost_per_year_usd",
    "maintenance_fte",
    "build_engineer_months",
    "infra_monthly_usd",
    "replay_search",
    "flag_needs",
)


def _range(figure: BySalary, money: bool) -> str:
    def fmt(value: float) -> str:
        return f"${value:,.0f}" if money else f"{value:.2f}"

    low, high = sorted((figure.min_location_salary, figure.max_location_salary))
    return fmt(low) if low == high else f"{fmt(low)}-{fmt(high)}"


def _with_summary(result: Estimate) -> Estimate:
    word = "Self-hosting PostHog" if result.option == "self_host" else "Building it"
    sb, hc = result.self_build, result.headcount
    lines = [
        f"{word} is estimated at {_range(sb.one_time_usd, True)} up front and {_range(sb.yearly_usd, True)} a year, "
        f"at {_range(sb.engineer_cost_per_year_usd, True)} a year per engineer, {sb.build_engineer_months:g} "
        f"engineer-months to build and a headcount of {sb.maintenance_fte:g} to run it."
        + (
            " The engineers' location is unknown, so this uses US salaries. engineer_cost_by_location has the other "
            "rows."
            if sb.engineer_cost_basis == "unknown_location"
            else ""
        ),
        f"PostHog costs ${result.posthog_current.monthly_usd:,.0f} a month for the same scope, "
        f"or ${result.posthog_after_reductions.monthly_usd:,.0f} a month after the reductions priced here.",
    ]
    if result.posthog_current.kept_on_posthog_monthly_usd:
        lines.append(
            f"The rest of the events stay on PostHog, at ${result.posthog_current.kept_on_posthog_monthly_usd:,.0f} "
            "a month on top of the build."
        )
    left = hc.monthly_left_for_engineers_usd
    if max(left.min_location_salary, left.max_location_salary) < 0:
        shortfall = BySalary(
            min_location_salary=-left.min_location_salary, max_location_salary=-left.max_location_salary
        )
        lines.append(
            f"The bill is {_range(shortfall, True)} a month short of the alternative's infrastructure and spread "
            "build cost, before any engineer runs it."
        )
    else:
        lines.append(
            f"After infrastructure and the spread build cost, the bill leaves {_range(left, True)} a month for "
            f"engineers, which pays for {_range(hc.headcount_to_beat_current_bill, False)} engineers, or "
            f"{_range(hc.headcount_to_beat_reduced_bill, False)} after reductions."
        )
    lines.append(
        f"The guide's typical headcount for this volume is {hc.typical_headcount_for_volume:g}, and the minimum to "
        f"own it is {hc.minimum_headcount_to_own_it:g}."
    )
    if hc.team_headcount_estimate is not None:
        lines.append(f"The team's own estimate is {hc.team_headcount_estimate:g}.")
    defaulted = [name for name in result.defaulted_inputs if name in _COST_DRIVING_INPUTS]
    if defaulted:
        lines.append(f"Defaults used: {', '.join(defaulted)}. Ask the user for their own figures.")
    return replace(result, summary=" ".join(lines))
