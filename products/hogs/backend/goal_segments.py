from hashlib import sha256
from json import dumps

from django.core.cache import cache

from posthog.dataclasses import frozen

from .goal_queries import GoalQuery, Sample, finite

PROPERTIES = (
    ("browser", "$browser"),
    ("os", "$os"),
    ("country", "country"),
    ("plan", "plan"),
    ("app_version", "app_version"),
    ("utm_source", "utm_source"),
)
SEGMENTS_PER_PROPERTY = 5


@frozen
class Comparison:
    before: Sample
    after: Sample

    def snapshot(self) -> dict:
        return {
            "before": self.before.snapshot(),
            "after": self.after.snapshot(),
        }


def _values(rows: list) -> list:
    values = []
    for row in rows:
        if isinstance(row, list):
            values.extend(_values(row))
        elif isinstance(row, dict):
            value = row.get("breakdown_value", row.get("breakdown"))
            if isinstance(value, list) and len(value) == 1:
                value = value[0]
            if type(value) in (str, int, float, bool) and value not in (
                "",
                "$$_posthog_breakdown_other_$$",
                "$$_posthog_breakdown_null_$$",
            ):
                values.append(value)
    return list(dict.fromkeys(values))


def _delta(before: float | None, after: float | None) -> float | None:
    return after - before if before is not None and after is not None else None


def _segment(query: GoalQuery, comparison: Comparison, name: str, key: str, value: str | int | float | bool) -> dict:
    prop = {"type": "event", "key": key, "value": [value], "operator": "exact"}
    before = query.sample(comparison.before.window, property_filter=prop)
    after = query.sample(comparison.after.window, property_filter=prop)
    delta = _delta(before.value, after.value)
    total_delta = _delta(comparison.before.value, comparison.after.value)
    complement = {**prop, "operator": "is_not"}
    level_gain = None
    level_gap = None
    if query.plain_count:
        rest = total_delta - delta if delta is not None and total_delta is not None else None
        rest_level = _delta(after.value, comparison.after.value)
        level_gap = _delta(after.value, rest_level)
    else:
        other_after = query.sample(after.window, property_filter=complement)
        rest_level = other_after.value
        level_gap = _delta(after.value, rest_level)
        rest = (
            _delta(query.sample(before.window, property_filter=complement).value, rest_level)
            if delta is not None
            else None
        )
        if (
            query.funnel
            and after.entrants is not None
            and after.converted is not None
            and other_after.entrants
            and other_after.converted is not None
            and comparison.after.entrants == after.entrants + other_after.entrants
            and comparison.after.converted == after.converted + other_after.converted
        ):
            numerator = other_after.converted * after.entrants - after.converted * other_after.entrants
            level_gain = numerator / other_after.entrants
            if after.entrants:
                level_gap = numerator / (other_after.entrants * after.entrants)
    return {
        "id": dumps([name, value], ensure_ascii=False),
        "property": name,
        "value": value,
        "before": before.value,
        "after": after.value,
        "before_entrants": before.entrants,
        "after_entrants": after.entrants,
        "before_converted": before.converted,
        "after_converted": after.converted,
        "unit": "ratio" if query.funnel else "value",
        "contribution": delta / total_delta if query.plain_count and total_delta and delta is not None else None,
        "gap": delta - rest if delta is not None and rest is not None else None,
        "rest_after": rest_level,
        "level_gap": level_gap,
        "level_gain": level_gain,
    }


def _funnel_steps(query: GoalQuery, comparison: Comparison) -> list[dict]:
    before, after = query.rows(comparison.before.window), query.rows(comparison.after.window)
    filters = query.source.get("funnelsFilter") or {}
    start = filters.get("funnelFromStep") or 0
    end = filters.get("funnelToStep")
    end = min(len(before), len(after)) - 1 if end is None else end
    return [
        {
            "id": dumps(["funnel_step", index + 1]),
            "property": "funnel_step",
            "value": index + 1,
            "before": finite(previous.get("count")),
            "after": finite(current.get("count")),
            "before_entrants": comparison.before.entrants,
            "after_entrants": comparison.after.entrants,
            "before_converted": None,
            "after_converted": None,
            "unit": "count",
            "contribution": None,
            "gap": None,
            "rest_after": None,
            "level_gap": None,
            "level_gain": None,
        }
        for index, (previous, current) in enumerate(zip(before, after))
        if start <= index <= end
    ]


def _measure(query: GoalQuery, comparison: Comparison) -> list[dict]:
    result = []
    for name, key in PROPERTIES:
        breakdown = {"breakdown": key, "breakdown_type": "event", "breakdown_limit": SEGMENTS_PER_PROPERTY}
        before = _values(query.rows(comparison.before.window, breakdown=breakdown))
        after = _values(query.rows(comparison.after.window, breakdown=breakdown))
        values = list(dict.fromkeys([*before, *after]))
        result.extend(_segment(query, comparison, name, key, value) for value in values)
    if query.funnel:
        result.extend(_funnel_steps(query, comparison))
    return result


def segment_table(query: GoalQuery, goal: dict, comparison: Comparison) -> list[dict]:
    payload = dumps(
        [query.team.pk, query.user.pk, goal["id"], goal["revision"], query.query, comparison.snapshot()], sort_keys=True
    )
    key = f"hogs:goal-segments:v3:{sha256(payload.encode()).hexdigest()}"
    rows = cache.get_or_set(key, lambda: _measure(query, comparison), timeout=86400)
    assert rows is not None
    return rows
