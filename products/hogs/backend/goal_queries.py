from datetime import date, datetime, time, timedelta
from json import dumps
from math import isfinite

from dateutil.relativedelta import relativedelta
from pydantic import BaseModel

from posthog.schema import FunnelVizType

from posthog.hogql.constants import LimitContext

from posthog.api.services.query import ExecutionMode, process_query_dict
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.dataclasses import frozen
from posthog.models import Team, User
from posthog.week_start_day import WeekStartDay

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.product_analytics.backend.facade.api import viewable_saved_queries

UNSUPPORTED = "This insight type cannot be compared yet."
TIME_TO_CONVERT_UNSUPPORTED = "Time to convert funnels cannot be compared yet. Link the step funnel instead."
MISSING_INSIGHT = "This saved insight is no longer available."
QUERY_FAILED = "Could not read this insight. Try again later."


@frozen
class Window:
    start: date
    end: date

    def snapshot(self) -> dict[str, str]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat()}


@frozen
class Sample:
    window: Window
    value: float | None
    entrants: float | None = None
    converted: float | None = None

    def snapshot(self) -> dict:
        return {**self.window.snapshot(), "value": self.value, "entrants": self.entrants, "converted": self.converted}


def move(day: date, period: str, offset: int) -> date:
    if period == "month":
        return day + relativedelta(months=offset)
    return day + timedelta(days=offset * (7 if period == "week" else 1))


def mature_end(team: Team, today: date, period: str) -> date:
    if period == "month":
        return today.replace(day=1)
    if period == "week":
        offset = 0 if team.week_start_day == WeekStartDay.MONDAY else 1
        return today - timedelta(days=(today.weekday() + offset) % 7)
    return today


def source_for(query: dict) -> dict:
    return query.get("source") or query


def measurement_series(query: dict) -> list[str]:
    return [
        row["event"] if row.get("event") else row.get("name") or f"Action {row['id']}"
        for row in source_for(query).get("series", [])
        if row.get("event") or row.get("id")
    ]


def measurement_population(source: dict, team: Team) -> dict:
    return {
        "series": source.get("series") or [],
        "properties": source.get("properties") or [],
        "test_account_filters": team.test_account_filters if source.get("filterTestAccounts") else [],
        "date_range": source.get("dateRange") or {},
        "interval": source.get("interval"),
        "time_zone": str(team.timezone_info),
    }


def render_measurement_population(population: dict, comparison: dict | None = None) -> str:
    lines = [
        f"Saved insight event series and series filters: {dumps(population['series'], ensure_ascii=False)}",
        f"Saved insight property filters: {dumps(population['properties'], ensure_ascii=False)}",
        f"Project test account filters used by the insight: {dumps(population['test_account_filters'], ensure_ascii=False)}",
        f"Saved insight date range: {dumps(population['date_range'], ensure_ascii=False)}",
        f"Saved insight interval: {population['interval'] or 'not set'}",
        f"Saved insight time zone: {population['time_zone']}",
    ]
    if comparison:
        before, after = (comparison[key] for key in ("before", "after"))
        lines.append(
            f"Comparison windows in {population['time_zone']} (start inclusive, end exclusive): "
            f"{before['start']} to {before['end']} before, {after['start']} to {after['end']} after."
        )
    return "\n".join(lines)


def research_comparison(trigger: dict) -> dict:
    return {
        "goal_revision": trigger["goal_revision"],
        "mode": trigger["mode"],
        "comparison": trigger["comparison"],
        "population": trigger.get("population"),
        "recorded_events": trigger.get("measurement", {}).get("recorded_events"),
        "event_property_keys": trigger.get("measurement", {}).get("event_property_keys", {}),
        "segments": [
            {key: row.get(key) for key in ("property", "value", "unit", "before", "after")}
            for row in trigger["segments"]
            if row["before"] is not None and row["after"] is not None
        ],
    }


def research_comparison_order(row: dict) -> tuple[str, bool]:
    return row["comparison"]["after"]["end"], row["mode"] == "measure"


def insight_period(query: dict) -> str | None:
    source = source_for(query)
    interval = source.get("interval")
    if interval in {"hour", "day", "week", "month"}:
        return "day" if interval == "hour" else interval
    retention = (source.get("retentionFilter") or {}).get("period")
    if isinstance(retention, str) and retention.lower() in {"day", "week", "month"}:
        return retention.lower()
    maths = {row.get("math") for row in source.get("series", [])}
    if "monthly_active" in maths:
        return "month"
    if "weekly_active" in maths:
        return "week"
    if source.get("kind") == "FunnelsQuery":
        window = funnel_delay(source).days
        return "day" if window <= 1 else "week" if window <= 7 else "month"
    return None


def goal_rhythm(team: Team, user: User, short_id: str) -> dict:
    row = next(iter(viewable_saved_queries(team=team, user=user, short_ids={short_id})), None)
    cadence = insight_period(row.query) if row and row.query else None
    return {"rhythm": {"period": cadence or "week", "source": "derived"}, "rhythm_pending": cadence is None}


def funnel_delay(source: dict) -> timedelta:
    filters = source.get("funnelsFilter") or {}
    length = filters.get("funnelWindowInterval") or 14
    unit = (filters.get("funnelWindowIntervalUnit") or "day").lower()
    if unit == "month":
        return timedelta(days=31 * length)
    return timedelta(**{f"{unit}s": length})


def unsupported_reason(source: dict) -> str | None:
    if source.get("kind") not in {"TrendsQuery", "FunnelsQuery"}:
        return UNSUPPORTED
    if source["kind"] == "FunnelsQuery":
        viz = (source.get("funnelsFilter") or {}).get("funnelVizType")
        if viz == FunnelVizType.TIME_TO_CONVERT:
            return TIME_TO_CONVERT_UNSUPPORTED
        if viz not in (None, FunnelVizType.STEPS, FunnelVizType.TRENDS):
            return UNSUPPORTED
    return None


def finite(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def trend_value(source: dict, rows: list) -> float | None:
    totals: list[float] = []
    filters = source.get("trendsFilter") or {}
    formula = any(filters.get(key) for key in ("formula", "formulas", "formulaNodes"))
    cumulative = filters.get("display") == "ActionsLineGraphCumulative"
    for row in rows:
        if row.get("order", 0) != 0 or row.get("compare_label") == "previous":
            continue
        if (total := finite(row.get("aggregated_value"))) is not None:
            totals.append(total)
        elif formula and (total := finite(row.get("count"))) is not None:
            totals.append(total)
        elif data := row.get("data"):
            values = [finite(value) for value in (data[-1:] if cumulative else data)]
            if any(value is None for value in values):
                return None
            totals.append(sum(value for value in values if value is not None))
    return finite(sum(totals)) if totals else None


def _funnel_sample(window: Window, rows: list, filters: dict) -> Sample:
    steps = [step for step in rows if isinstance(step, dict) and step.get("compare_label") != "previous"]
    start = filters.get("funnelFromStep") or 0
    end = filters.get("funnelToStep")
    if end is None:
        end = len(steps) - 1
    if not 0 <= start < end < len(steps):
        return Sample(window=window, value=None)
    entrants, converted = finite(steps[start].get("count")), finite(steps[end].get("count"))
    return Sample(
        window=window,
        value=converted / entrants if entrants and converted is not None else None,
        entrants=entrants,
        converted=converted,
    )


@frozen
class GoalQuery:
    team: Team
    user: User
    access: UserAccessControl
    query: dict

    @property
    def source(self) -> dict:
        return source_for(self.query)

    @property
    def funnel(self) -> bool:
        return self.source["kind"] == "FunnelsQuery"

    @property
    def plain_count(self) -> bool:
        series = self.source.get("series") or []
        filters = self.source.get("trendsFilter") or {}
        return (
            not self.funnel
            and len(series) == 1
            and series[0].get("kind") in {"EventsNode", "ActionsNode"}
            and series[0].get("math") in (None, "total")
            and not any(filters.get(key) for key in ("formula", "formulas", "formulaNodes"))
        )

    def closed_day(self, now: datetime) -> date:
        local = now.astimezone(self.team.timezone_info)
        if self.funnel:
            local -= funnel_delay(self.source)
        return local.date()

    def bounds(self, period: str, now: datetime) -> date:
        return mature_end(self.team, self.closed_day(now), period)

    def rows(self, window: Window, *, breakdown: dict | None = None, property_filter: dict | None = None) -> list:
        source = self.source
        zone = self.team.timezone_info
        ranged = {
            **source,
            "dateRange": {
                **(source.get("dateRange") or {}),
                "date_from": datetime.combine(window.start, time.min, tzinfo=zone).isoformat(),
                "date_to": (
                    datetime.combine(window.end, time.min, tzinfo=zone) - timedelta(microseconds=1)
                ).isoformat(),
                "explicitDate": True,
                "excludeIncompletePeriods": False,
            },
        }
        ranged.pop("compareFilter", None)
        ranged.pop("breakdownFilter", None)
        if breakdown:
            ranged["breakdownFilter"] = breakdown
        if property_filter:
            existing = source.get("properties") or []
            if isinstance(existing, dict):
                ranged["properties"] = {
                    "type": "AND",
                    "values": [existing, {"type": "AND", "values": [property_filter]}],
                }
            else:
                ranged["properties"] = [*existing, property_filter]
        if self.funnel:
            ranged["funnelsFilter"] = {**(source.get("funnelsFilter") or {}), "funnelVizType": "steps"}
        query = {**self.query, "source": ranged} if "source" in self.query else ranged
        with tags_context(product=Product.PRODUCT_ANALYTICS, feature=Feature.INSIGHT, team_id=self.team.pk):
            response = process_query_dict(
                self.team,
                query,
                user=self.user,
                user_access_control=self.access,
                limit_context=LimitContext.QUERY_ASYNC,
                execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
            )
        data = response.model_dump() if isinstance(response, BaseModel) else response
        if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("results"), list):
            raise ValueError(QUERY_FAILED)
        return data["results"]

    def sample(self, window: Window, *, rows: list | None = None, property_filter: dict | None = None) -> Sample:
        if rows is None:
            rows = self.rows(window, property_filter=property_filter)
        if self.funnel:
            return _funnel_sample(window, rows, self.source.get("funnelsFilter") or {})
        value = trend_value(self.source, rows)
        return Sample(window=window, value=0 if self.plain_count and not rows else value)
