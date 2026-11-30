"""A `dashboard-v2` document converted from a v1 dashboard, so a person can move a dashboard over without rebuilding it.

Each insight tile becomes a chart that runs the insight's query inline, and each text tile becomes a markdown tile. The
conversion reads the insights once: later edits to them do not reach the board. Button tiles become markdown links. Tiles the
board has no panel for, such as widgets, are left out.
"""

import re
from collections.abc import Iterable
from typing import Any

from posthog.schema_enums import ChartDisplayType
from posthog.utils import generate_short_id

from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.dashboards.backend.v2.board_schema import CURRENT_SCHEMA_VERSION

# v1 lays tiles on 12 columns of 80px rows; v2 on 24 columns of 10px rows with 12px gaps.
_V1_COLUMNS = 12
_V1_COLUMNS_TO_V2 = 2
_V1_ROW_PX = 80 + 16
_V2_ROW_PX = 10 + 12
_V1_DEFAULT_PLACE = {"w": 6, "h": 5}

_VIZ_BY_DISPLAY = {
    ChartDisplayType.ACTIONS_AREA_GRAPH: "area",
    ChartDisplayType.ACTIONS_BAR: "bar",
    ChartDisplayType.ACTIONS_STACKED_BAR: "bar",
    ChartDisplayType.ACTIONS_UNSTACKED_BAR: "bar",
    ChartDisplayType.BOLD_NUMBER: "metric",
    ChartDisplayType.METRIC: "metric",
    ChartDisplayType.ACTIONS_TABLE: "table",
    ChartDisplayType.ACTIONS_PIE: "pie",
    ChartDisplayType.ACTIONS_DONUT: "pie",
    ChartDisplayType.ACTIONS_PROPORTION_BAR: "proportion",
    ChartDisplayType.TWO_DIMENSIONAL_HEATMAP: "heatmap",
    ChartDisplayType.CALENDAR_HEATMAP: "heatmap",
    ChartDisplayType.BOX_PLOT: "box-plot",
    ChartDisplayType.SLOPE_GRAPH: "slope",
    ChartDisplayType.SCATTER_PLOT: "scatter",
}
_VIZ_BY_KIND = {"FunnelsQuery": "funnel", "PathsQuery": "sankey", "LifecycleQuery": "bar"}


def _viz(query: dict[str, Any]) -> dict[str, Any]:
    source = query.get("source") if isinstance(query.get("source"), dict) else query
    kind_viz = _VIZ_BY_KIND.get(source.get("kind"))
    if kind_viz:
        return {"type": kind_viz}
    display = query.get("display") or (source.get("trendsFilter") or {}).get("display")
    if display == ChartDisplayType.ACTIONS_BAR_VALUE:
        return {"type": "bar", "options": {"orientation": "horizontal"}}
    return {"type": _VIZ_BY_DISPLAY.get(display, "line")}


def _v1_place(layouts: Any, next_y: int) -> dict[str, int]:
    sm = layouts.get("sm") if isinstance(layouts, dict) else None
    if isinstance(sm, dict) and all(isinstance(sm.get(key), int) for key in ("x", "y", "w", "h")):
        return sm
    return {"x": 0, "y": next_y, **_V1_DEFAULT_PLACE}


def _v2_place(sm: dict[str, int]) -> dict[str, int]:
    return {
        "x": max(sm["x"], 0) * _V1_COLUMNS_TO_V2,
        "y": max(round(sm["y"] * _V1_ROW_PX / _V2_ROW_PX), 0),
        "w": max(sm["w"], 1) * _V1_COLUMNS_TO_V2,
        "h": max(round(sm["h"] * _V1_ROW_PX / _V2_ROW_PX), 1),
    }


_LEADING_HEADING = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*(?:\n+|$)")


def _markdown_panel(body: str) -> dict[str, Any]:
    """v1 text cards have no title, so a leading heading stands in for one. v2 shows it as the tile title."""
    if match := _LEADING_HEADING.match(body):
        return {"type": "markdown", "title": match[1], "config": {"text": body[match.end() :]}}
    return {"type": "markdown", "config": {"text": body}}


def _panel(tile: DashboardTile) -> dict[str, Any] | None:
    appearance = {"backgroundColor": "transparent"} if tile.transparent_background else None
    if tile.insight is not None:
        insight = tile.insight
        if not isinstance(insight.query, dict) or not insight.query.get("kind"):
            return None
        panel: dict[str, Any] = {
            "type": "chart",
            "title": insight.name or insight.derived_name or "Untitled insight",
            "config": {"query": {"language": "query", "query": insight.query}, "viz": _viz(insight.query)},
        }
        if insight.description:
            panel["description"] = insight.description
    elif tile.text is not None:
        panel = _markdown_panel(tile.text.body or "")
        appearance = {"backgroundColor": "transparent", "border": False}
    elif tile.button_tile is not None:
        button = tile.button_tile
        label = re.sub(r"([\\\[\]])", r"\\\1", button.text or button.url)
        panel = {"type": "markdown", "config": {"text": f"[{label}](<{button.url.replace('>', '%3E')}>)"}}
        appearance = {"backgroundColor": "transparent", "border": False}
    else:
        return None
    if appearance:
        panel["appearance"] = appearance
    return panel


def _rebased(tiles: list[tuple[dict[str, int], dict[str, Any]]]) -> list[dict[str, Any]]:
    """v2 tiles whose top row is 0, from (v1 place, panel) pairs."""
    top = min((sm["y"] for sm, _ in tiles), default=0)
    return [
        {"id": generate_short_id(), "place": _v2_place({**sm, "y": sm["y"] - top}), "panel": panel}
        for sm, panel in tiles
    ]


def _bottom(tiles: list[dict[str, Any]]) -> int:
    return max((tile["place"]["y"] + tile["place"]["h"] for tile in tiles), default=0)


_V1_RELATIVE = re.compile(r"^-(\d+)([hdwmy])$")
# v1 writes months as `m`; v2 reads `m` as minutes and `M` as months.
_V2_UNIT = {"h": "h", "d": "d", "w": "w", "m": "M", "y": "y"}
# v1 displays a board has no chart for yet. A conversion would draw them as something else, so it is refused.
_UNSUPPORTED_DISPLAYS = {
    ChartDisplayType.WORLD_MAP: "world maps",
}
# Web links and in-app paths only, so a converted link never runs script.
_SAFE_URL = re.compile(r"^(https?://|/(?!/))", re.IGNORECASE)
_V1_DATE_KEYS = {"date_from", "date_to", "explicitDate"}


def _time_point(v1: str | None, default: str | None) -> str | None:
    if not v1:
        return default
    if match := _V1_RELATIVE.match(v1):
        return f"now-{match[1]}{_V2_UNIT[match[2]]}"
    if re.match(r"^\d{4}-\d{2}-\d{2}", v1):
        return v1
    return None


def _time_range(filters: dict[str, Any]) -> dict[str, str] | None:
    """v1's dashboard date range as a v2 `time`, or None when it has none or v2 can't express it."""
    if not filters.get("date_from"):
        return None
    start, end = _time_point(filters["date_from"], None), _time_point(filters.get("date_to"), "now")
    return {"from": start, "to": end} if start and end else None


def unsupported_reason(dashboard: Dashboard, tiles: Iterable[DashboardTile]) -> str | None:
    """Why the dashboard can't be converted faithfully to a board yet, or None when it can."""
    filters = dashboard.filters or {}
    if dashboard.variables:
        return "It uses SQL variables, which v2 dashboards don't support yet."
    if dashboard.quick_filter_ids or any(value for key, value in filters.items() if key not in _V1_DATE_KEYS):
        return "It uses dashboard filters, which v2 dashboards don't support yet."
    if filters.get("date_from") and _time_range(filters) is None:
        return "Its date range can't be shown on a v2 dashboard yet."
    for tile in tiles:
        if tile.widget_id is not None:
            return "It has widget tiles, which v2 dashboards don't support yet."
        if tile.text is not None and "![" in (tile.text.body or ""):
            return "It has text cards with images, which v2 dashboards don't support yet."
        if tile.button_tile is not None and not _SAFE_URL.match(tile.button_tile.url or ""):
            return "It has button tiles with links v2 dashboards can't open yet."
        if tile.insight is None:
            continue
        query = tile.insight.query
        if not isinstance(query, dict) or not query.get("kind"):
            return f'The insight "{tile.insight.name or tile.insight.derived_name}" has no query to copy.'
        source = query.get("source") if isinstance(query.get("source"), dict) else query
        if source.get("variables"):
            return "It has insights with SQL variables, which v2 dashboards don't support yet."
        display = query.get("display") or (source.get("trendsFilter") or {}).get("display")
        if display in _UNSUPPORTED_DISPLAYS:
            return f"It has {_UNSUPPORTED_DISPLAYS[display]}, which v2 dashboards don't support yet."
    return None


def board_spec_from_dashboard(dashboard: Dashboard, tiles: Iterable[DashboardTile]) -> tuple[dict[str, Any], int]:
    """The document, and how many tiles had no v2 panel and were left out.

    `tiles` come in layout order. A v1 tile group becomes a tab when the dashboard shows its groups as tabs, and a
    section otherwise. Each group starts where its first tile is, as v1 draws it.
    """
    customization = dashboard.customization if isinstance(dashboard.customization, dict) else {}
    group_meta = customization.get("groups") if isinstance(customization.get("groups"), dict) else {}
    as_tabs = customization.get("group_display") == "tabs"

    buckets: dict[str | None, list[tuple[dict[str, int], dict[str, Any]]]] = {}
    skipped = 0
    next_y = 0
    for tile in tiles:
        panel = _panel(tile)
        if panel is None:
            skipped += 1
            continue
        # v1 stacks a tile with no saved layout below the ones placed so far.
        sm = _v1_place(tile.layouts, next_y)
        next_y = max(next_y, sm["y"] + sm["h"])
        buckets.setdefault(tile.group_key or None, []).append((sm, panel))

    def group_title(key: str, index: int) -> str:
        meta = group_meta.get(key)
        title = meta.get("title") if isinstance(meta, dict) else None
        return title if isinstance(title, str) and title else f"Group {index}"

    tabs: list[dict[str, Any]] = []
    if as_tabs and any(key is not None for key in buckets):
        for index, (key, bucket) in enumerate(buckets.items(), start=1):
            title = "Other tiles" if key is None else group_title(key, index)
            tabs.append({"id": generate_short_id(), "title": title, "tiles": _rebased(bucket)})
    else:
        board_tiles: list[dict[str, Any]] = []
        for index, (key, bucket) in enumerate(buckets.items(), start=1):
            top = round(min(sm["y"] for sm, _ in bucket) * _V1_ROW_PX / _V2_ROW_PX)
            inner = _rebased(bucket)
            if key is None:
                board_tiles += [{**tile, "place": {**tile["place"], "y": tile["place"]["y"] + top}} for tile in inner]
                continue
            section = {"type": "section", "title": group_title(key, index), "tiles": inner}
            place = {"x": 0, "y": top, "w": _V1_COLUMNS * _V1_COLUMNS_TO_V2, "h": _bottom(inner) + 1}
            board_tiles.append({"id": generate_short_id(), "place": place, "panel": section})
        tabs.append({"id": generate_short_id(), "title": "Overview", "tiles": board_tiles})

    spec: dict[str, Any] = {
        "version": CURRENT_SCHEMA_VERSION,
        "title": dashboard.name or "Untitled dashboard",
        "tabs": tabs,
    }
    if dashboard.description:
        spec["description"] = dashboard.description
    if time := _time_range(dashboard.filters or {}):
        spec["time"] = time
    if tags := list(dashboard.tagged_items.values_list("tag__name", flat=True)):
        spec["tags"] = tags
    return spec, skipped
