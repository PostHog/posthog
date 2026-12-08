import json
import time
from pathlib import Path
from typing import Any

import pytest

from products.metrics.backend.dashboard_import.display import MappedUnit, map_color, map_thresholds, map_unit
from products.metrics.backend.dashboard_import.grafana import GrafanaDashboardParser, GrafanaImportError, relative_date
from products.metrics.backend.dashboard_import.grafana_variables import TemplateVariables
from products.metrics.backend.dashboard_import.layout import RequestedBox, close_dropped_gaps, place_screenshot_boxes
from products.metrics.backend.dashboard_import.promql_text import (
    AGGREGATORS,
    KEYWORDS,
    carry_variable_references,
    combine_targets,
    drop_match_all_matchers,
    metric_names,
    strip_grafana_ranges,
)
from products.metrics.backend.dashboard_import.spec import GridLayout, Threshold
from products.metrics.backend.dashboard_import.tiles import display_settings

DASHBOARD: dict[str, Any] = {
    "title": "Checkout service",
    "time": {"from": "now-6h", "to": "now"},
    "templating": {
        "list": [
            {
                "name": "job",
                "type": "query",
                "query": {"query": "label_values(up, job)", "refId": "PrometheusVariableQueryEditor-VariableQuery"},
                "current": {"text": "checkout", "value": "checkout"},
            },
            {
                "name": "instance",
                "type": "query",
                "includeAll": True,
                "allValue": ".*",
                "current": {"text": "All", "value": "$__all"},
            },
            {"name": "route", "type": "custom", "current": {"text": "/a + /b.c", "value": ["/a", "/b.c"]}},
        ]
    },
    "panels": [
        {"id": 1, "type": "row", "title": "Traffic", "gridPos": {"x": 0, "y": 0, "w": 24, "h": 1}},
        {
            "id": 2,
            "type": "timeseries",
            "title": "Request rate",
            "gridPos": {"x": 0, "y": 1, "w": 12, "h": 8},
            "datasource": {"type": "prometheus", "uid": "prom"},
            "fieldConfig": {"defaults": {"unit": "reqps", "custom": {"stacking": {"mode": "normal"}}}},
            "targets": [
                {
                    "refId": "A",
                    "expr": 'sum by (code) (rate(orders_total{job="$job", instance=~"$instance"}[$__rate_interval]))',
                }
            ],
        },
        {
            "id": 3,
            "type": "stat",
            "title": "Error ratio",
            "gridPos": {"x": 12, "y": 1, "w": 6, "h": 4},
            "fieldConfig": {
                "defaults": {
                    "unit": "percentunit",
                    "thresholds": {"steps": [{"color": "green", "value": None}, {"color": "#F2495C", "value": 0.05}]},
                }
            },
            "options": {"reduceOptions": {"calcs": ["mean"]}},
            "targets": [{"refId": "A", "expr": 'sum(rate(order_errors_total{route=~"$route"}[5m]))'}],
        },
        {"id": 4, "type": "news", "title": "Feed", "gridPos": {"x": 18, "y": 1, "w": 6, "h": 4}},
        {
            "id": 5,
            "type": "row",
            "title": "Logs",
            "collapsed": True,
            "gridPos": {"x": 0, "y": 9, "w": 24, "h": 1},
            "panels": [
                {
                    "id": 6,
                    "type": "logs",
                    "title": "Errors",
                    "gridPos": {"x": 0, "y": 10, "w": 24, "h": 8},
                    "datasource": {"type": "loki", "uid": "loki"},
                    "targets": [{"refId": "A", "expr": '{job="$job"} |= "error"'}],
                }
            ],
        },
        {
            "id": 7,
            "type": "text",
            "gridPos": {"x": 0, "y": 19, "w": 8, "h": 3},
            "options": {"mode": "markdown", "content": "Runbook: see the wiki"},
        },
        {
            "id": 8,
            "type": "timeseries",
            "title": "Unknown cluster",
            "gridPos": {"x": 8, "y": 19, "w": 8, "h": 6},
            "targets": [{"refId": "A", "expr": 'up{cluster="$cluster"}'}],
        },
    ],
}


def _overlaps(first: GridLayout, second: GridLayout) -> bool:
    return (
        first.x < second.x + second.w
        and second.x < first.x + first.w
        and first.y < second.y + second.h
        and second.y < first.y + first.h
    )


def test_parses_panels_into_queries_displays_and_a_grid_without_overlaps() -> None:
    spec = GrafanaDashboardParser(DASHBOARD).parse()
    panels = {panel.key: panel for panel in spec.panels}

    assert spec.title == "Checkout service"
    assert spec.date_from == "-6h"
    assert [panel.key for panel in spec.panels] == ["p1", "p2", "p3", "p4", "p5", "p6", "p7", "p8"]
    assert {key: panel.kind for key, panel in panels.items()} == {
        "p1": "row",
        "p2": "timeseries",
        "p3": "stat",
        "p4": "unsupported",
        "p5": "row",
        "p6": "logs",
        "p7": "text",
        "p8": "timeseries",
    }
    assert panels["p2"].targets[0].expr == 'sum by (code) (rate(orders_total{job="checkout"}))'
    assert panels["p2"].targets[0].templated_expr == 'sum by (code) (rate(orders_total{job="$job"}))'
    assert panels["p3"].targets[0].templated_expr == 'sum(rate(order_errors_total{route=~"$route"}[5m]))'
    assert spec.metric_variables == [
        {
            "name": "job",
            "source": "promql",
            "query": "label_values(up, job)",
            "current": {"values": ["checkout"]},
        },
        {"name": "route", "source": "custom", "customValues": ["/a", "/b.c"], "current": {"values": ["/a", "/b.c"]}},
    ]
    assert (panels["p2"].display.type, panels["p2"].display.unit) == ("area", "{req}/s")
    assert panels["p3"].targets[0].expr == 'sum(rate(order_errors_total{route=~"(/a|/b\\\\.c)"}[5m]))'
    assert (panels["p3"].display.unit, panels["p3"].display.reduce) == ("1", "mean")
    assert panels["p3"].display.thresholds == [
        Threshold(color="success", value=-0.95),
        Threshold(color="danger", value=0.05),
    ]
    assert panels["p4"].skip_reason == 'PostHog has no "news" panel.'
    assert panels["p6"].targets[0].language == "logql"
    assert panels["p7"].text == "Runbook: see the wiki"
    assert panels["p8"].targets[0].unresolved_variables == ["cluster"]
    assert "The variable $cluster has no saved value." in panels["p8"].notes

    assert panels["p1"].layout == GridLayout(x=0, y=0, w=12, h=1)
    assert (panels["p2"].layout.x, panels["p2"].layout.w, panels["p2"].layout.h) == (0, 6, 3)
    assert (panels["p3"].layout.x, panels["p3"].layout.w) == (6, 3)
    assert panels["p6"].layout.y > panels["p5"].layout.y
    layouts = [panel.layout for panel in spec.panels]
    assert not any(_overlaps(a, b) for index, a in enumerate(layouts) for b in layouts[index + 1 :])


def _grid_panel(panel_type: str, x: int, y: int, w: int, h: int) -> dict[str, Any]:
    return {"type": panel_type, "gridPos": {"x": x, "y": y, "w": w, "h": h}}


@pytest.mark.parametrize(
    "panels, expected",
    [
        pytest.param(
            [_grid_panel("text", 5 * index, 0, 5, 8) for index in range(3)],
            [(0, 0, 3), (3, 0, 2), (5, 0, 3)],
            id="odd_grafana_widths_stay_side_by_side",
        ),
        pytest.param(
            [_grid_panel("stat", 2 * index, 0, 2, 3) for index in range(6)],
            [(0, 0, 2), (2, 0, 2), (4, 0, 2), (6, 0, 2), (8, 0, 2), (10, 0, 2)],
            id="panels_below_the_minimum_width_move_apart_into_free_columns",
        ),
        pytest.param(
            [
                _grid_panel("gauge", 0, 0, 12, 5),
                _grid_panel("timeseries", 12, 0, 12, 8),
                *[_grid_panel("stat", 2 * index, 5, 2, 3) for index in range(6)],
            ],
            [(0, 0, 6), (6, 0, 6), (0, 2, 2), (2, 2, 2), (4, 2, 2), (0, 4, 2), (2, 4, 2), (4, 4, 2)],
            id="panels_below_the_minimum_width_wrap_beside_a_taller_panel",
        ),
        pytest.param(
            [_grid_panel("timeseries", 0, 0, 12, 8), *[_grid_panel("stat", 2 * index, 8, 2, 3) for index in range(6)]],
            [(0, 0, 6), (0, 3, 2), (2, 3, 2), (4, 3, 2), (6, 3, 2), (8, 3, 2), (10, 3, 2)],
            id="panels_that_move_apart_stay_below_the_panel_above_them",
        ),
    ],
)
def test_grafana_panels_in_one_row_stay_side_by_side(
    panels: list[dict[str, Any]], expected: list[tuple[int, int, int]]
) -> None:
    dashboard = {"title": "Rows", "panels": [{"id": index, **panel} for index, panel in enumerate(panels)]}

    layouts = [panel.layout for panel in GrafanaDashboardParser(dashboard).parse().panels]

    assert [(layout.x, layout.y, layout.w) for layout in layouts] == expected


def test_a_dashboard_over_the_panel_limit_keeps_the_first_panels_and_reports_the_total() -> None:
    panels = [{"id": index, **_grid_panel("stat", 0, index, 24, 3)} for index in range(160)]

    spec = GrafanaDashboardParser({"title": "Large", "panels": panels}).parse()

    assert len(spec.panels) == 150
    assert spec.notes == ["The dashboard has 160 panels. The import reads the first 150."]


def test_legacy_rows_place_spans_side_by_side_under_a_title() -> None:
    spec = GrafanaDashboardParser(
        {
            "rows": [
                {
                    "title": "Hosts",
                    "showTitle": True,
                    "height": "250px",
                    "panels": [
                        {"id": 1, "type": "graph", "span": 6, "targets": [{"expr": "node_load1"}]},
                        {"id": 2, "type": "singlestat", "span": 6, "valueName": "current", "targets": [{"expr": "up"}]},
                    ],
                }
            ]
        }
    ).parse()

    header, graph, single_stat = spec.panels
    assert header.layout == GridLayout(x=0, y=0, w=12, h=1)
    assert (graph.layout.x, graph.layout.y, graph.layout.w) == (0, 1, 6)
    assert (single_stat.layout.x, single_stat.layout.y, single_stat.layout.w) == (6, 1, 6)
    assert single_stat.display.reduce == "last"


@pytest.mark.parametrize(
    "panel, shows_graph",
    [
        ({"type": "stat", "options": {"graphMode": "area"}}, True),
        ({"type": "stat", "options": {"graphMode": "none"}}, False),
        ({"type": "stat"}, True),
        # Legacy singlestat panels hide the sparkline unless they turn it on.
        ({"type": "singlestat", "sparkline": {"show": True}}, True),
        ({"type": "singlestat"}, False),
        ({"type": "gauge", "options": {"graphMode": "none"}}, True),
    ],
)
def test_maps_the_stat_graph_mode(panel: dict[str, Any], shows_graph: bool) -> None:
    spec = GrafanaDashboardParser({"panels": [{**panel, "id": 1, "targets": [{"expr": "up"}]}]}).parse()

    assert ("statSparkline" not in display_settings(spec.panels[0].display)) == shows_graph


@pytest.mark.parametrize(
    "raw, expected_title",
    [
        ({"dashboard": {"title": "Wrapped", "panels": [{"type": "text", "options": {"content": "x"}}]}}, "Wrapped"),
        (
            {
                "apiVersion": "dashboard.grafana.app/v1beta1",
                "kind": "Dashboard",
                "spec": {"title": "Resource", "panels": [{"type": "text", "options": {"content": "x"}}]},
            },
            "Resource",
        ),
    ],
)
def test_reads_wrapped_dashboards(raw: dict[str, Any], expected_title: str) -> None:
    assert GrafanaDashboardParser(raw).parse().title == expected_title


def _v2_element(panel: dict[str, Any], *, alpha: bool) -> dict[str, Any]:
    datasource = panel.get("datasource") or {"type": "prometheus", "uid": "prom"}
    queries = []
    for target in panel.get("targets", []):
        body = {key: value for key, value in target.items() if key != "refId"}
        if alpha:
            query: dict[str, Any] = {"kind": datasource["type"], "spec": body}
            spec = {"refId": target["refId"], "hidden": False, "query": query, "datasource": datasource}
        else:
            query = {
                "kind": "DataQuery",
                "group": datasource["type"],
                "version": "v0",
                "datasource": {"name": datasource["uid"]},
                "spec": body,
            }
            spec = {"refId": target["refId"], "hidden": False, "query": query}
        queries.append({"kind": "PanelQuery", "spec": spec})
    viz_spec = {"options": panel.get("options", {}), "fieldConfig": panel.get("fieldConfig", {"defaults": {}})}
    viz = (
        {"kind": panel["type"], "spec": viz_spec}
        if alpha
        else {"kind": "VizConfig", "group": panel["type"], "version": "12.2.0", "spec": viz_spec}
    )
    return {
        "kind": "Panel",
        "spec": {
            "id": panel["id"],
            "title": panel.get("title", ""),
            "data": {"kind": "QueryGroup", "spec": {"queries": queries, "transformations": []}},
            "vizConfig": viz,
        },
    }


def _v2_item(panel_id: int, x: int, y: int, width: int, height: int) -> dict[str, Any]:
    reference = {"kind": "ElementReference", "name": f"panel-{panel_id}"}
    return {"kind": "GridLayoutItem", "spec": {"x": x, "y": y, "width": width, "height": height, "element": reference}}


def _v2_dashboard(*, alpha: bool) -> dict[str, Any]:
    """The classic DASHBOARD fixture as a Grafana v2 resource, with the same panels in the same places."""
    classic = [panel for panel in DASHBOARD["panels"] if panel["type"] != "row"] + DASHBOARD["panels"][4]["panels"]
    elements = {f"panel-{panel['id']}": _v2_element(panel, alpha=alpha) for panel in classic}
    traffic = [_v2_item(2, 0, 0, 12, 8), _v2_item(3, 12, 0, 6, 4), _v2_item(4, 18, 0, 6, 4)]
    logs = [_v2_item(6, 0, 0, 24, 8), _v2_item(7, 0, 9, 8, 3), _v2_item(8, 8, 9, 8, 6)]
    if alpha:
        layout: dict[str, Any] = {
            "kind": "GridLayout",
            "spec": {
                "items": [
                    {"kind": "GridLayoutRow", "spec": {"y": 0, "title": "Traffic", "elements": traffic}},
                    {"kind": "GridLayoutRow", "spec": {"y": 9, "title": "Logs", "collapsed": True, "elements": logs}},
                ]
            },
        }
    else:
        layout = {
            "kind": "RowsLayout",
            "spec": {
                "rows": [
                    {
                        "kind": "RowsLayoutRow",
                        "spec": {"title": title, "layout": {"kind": "GridLayout", "spec": {"items": items}}},
                    }
                    for title, items in (("Traffic", traffic), ("Logs", logs))
                ]
            },
        }
    variables = [
        {"kind": "QueryVariable", "spec": {"name": "job", "current": {"text": "checkout", "value": "checkout"}}},
        {
            "kind": "QueryVariable",
            "spec": {
                "name": "instance",
                "includeAll": True,
                "allValue": ".*",
                "current": {"text": "All", "value": "$__all"},
                "query": {"kind": "DataQuery", "group": "prometheus", "spec": {"query": "label_values(instance)"}},
            },
        },
        {
            "kind": "CustomVariable",
            "spec": {"name": "route", "current": {"text": "/a + /b.c", "value": ["/a", "/b.c"]}},
        },
    ]
    return {
        "apiVersion": "dashboard.grafana.app/v2alpha1" if alpha else "dashboard.grafana.app/v2beta1",
        "kind": "Dashboard",
        "metadata": {"name": "checkout"},
        "spec": {
            "title": "Checkout service",
            "timeSettings": {"from": "now-6h", "to": "now"},
            "variables": variables,
            "elements": elements,
            "layout": layout,
        },
    }


def _comparable(raw: dict[str, Any]) -> list[tuple[Any, ...]]:
    # Row panels have no id in v2, so only their title and place are compared.
    return [
        (
            panel.kind if panel.kind == "row" else panel.key,
            panel.title,
            panel.kind,
            panel.layout,
            [target.expr for target in panel.targets],
            panel.display,
            panel.text,
            panel.notes,
        )
        for panel in GrafanaDashboardParser(raw).parse().panels
    ]


@pytest.mark.parametrize("alpha", [False, True])
def test_reads_a_v2_resource_like_the_same_classic_dashboard(alpha: bool) -> None:
    v2 = _v2_dashboard(alpha=alpha)

    spec = GrafanaDashboardParser(v2).parse()
    assert spec.date_from == "-6h"
    assert _comparable(v2) == _comparable(DASHBOARD)
    assert {variable["name"]: variable.get("query") for variable in spec.metric_variables}["instance"] == (
        "label_values(instance)"
    )


def test_places_v2_auto_grid_panels_in_columns_under_each_tab() -> None:
    auto_grid = {
        "kind": "AutoGridLayout",
        "spec": {
            "maxColumnCount": 2,
            "items": [
                {"kind": "AutoGridLayoutItem", "spec": {"element": {"kind": "ElementReference", "name": name}}}
                for name in ("panel-2", "panel-3", "panel-8")
            ],
        },
    }
    spec = GrafanaDashboardParser(
        {
            "elements": _v2_dashboard(alpha=False)["spec"]["elements"],
            "layout": {
                "kind": "TabsLayout",
                "spec": {"tabs": [{"kind": "TabsLayoutTab", "spec": {"title": "Overview", "layout": auto_grid}}]},
            },
        }
    ).parse()

    assert [(panel.title, panel.layout.x, panel.layout.w) for panel in spec.panels] == [
        ("Overview", 0, 12),
        ("Request rate", 0, 6),
        ("Error ratio", 6, 6),
        ("Unknown cluster", 0, 6),
    ]


@pytest.mark.parametrize(
    "raw, message",
    [
        ([], "one JSON object"),
        ({"title": "No panels"}, "has no panels"),
        (
            {"apiVersion": "dashboard.grafana.app/v2beta1", "spec": {"elements": {}, "layout": {}}},
            "no panels to import",
        ),
    ],
)
def test_rejects_input_that_is_not_a_dashboard(raw: Any, message: str) -> None:
    with pytest.raises(GrafanaImportError, match=message):
        GrafanaDashboardParser(raw).parse()


@pytest.mark.parametrize(
    "grafana_from, expected",
    [
        ("now-6h", "-6h"),
        ("now-15m", "-15M"),
        ("now-30d", "-30d"),
        ("now-3M", "-3m"),
        ("now/d", "dStart"),
        ("now-1w/w", "-1wStart"),
        ("2026-01-01T00:00:00Z", None),
    ],
)
def test_maps_the_time_range_to_a_date_filter(grafana_from: str, expected: str | None) -> None:
    assert relative_date(grafana_from) == expected


# The browser importer's promqlText.test.ts reads the same file, so both importers find the same metric names.
PROMQL_TEXT_GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "promql_text_golden.json").read_text())


@pytest.mark.parametrize("expr, expected", [(case["query"], case["metrics"]) for case in PROMQL_TEXT_GOLDEN["cases"]])
def test_finds_the_metric_names_of_an_expression(expr: str, expected: list[str]) -> None:
    assert metric_names(expr) == expected


def test_reserved_words_match_the_golden_file() -> None:
    assert sorted(AGGREGATORS) == PROMQL_TEXT_GOLDEN["aggregators"]
    assert sorted(KEYWORDS) == PROMQL_TEXT_GOLDEN["keywords"]


@pytest.mark.parametrize(
    "expr, expected",
    [
        ("rate(a[$__rate_interval]) + increase(b[${__interval}])", "rate(a) + increase(b)"),
        # The query runner fills the dashboard range, so it stays.
        ("increase(a[$__range])", "increase(a[$__range])"),
        (
            "increase(a[${__range_s}s]) / increase(b[${__range_ms}ms])",
            "increase(a[${__range_s}s]) / increase(b[${__range_ms}ms])",
        ),
        ("rate(a[5m])", "rate(a[5m])"),
        ('rate(a{path="[$__interval]"}[1m])', 'rate(a{path="[$__interval]"}[1m])'),
    ],
)
def test_rewrites_grafana_step_ranges_to_the_query_step(expr: str, expected: str) -> None:
    assert strip_grafana_ranges(expr) == expected


@pytest.mark.parametrize(
    "expr, expected",
    [
        ('up{job=~".*", env="prod"}', 'up{env="prod"}'),
        ('up{job=~".*"}', "up"),
        ('up{job=~".+"}', 'up{job=~".+"}'),
        ('{__name__=~".*"}', '{__name__=~".+"}'),
        ('up or {job=~".*"}', 'up or {__name__=~".+"}'),
        ('{job=~".*", env!="dev"}', '{__name__=~".+", env!="dev"}'),
        ('{job=~".*", env="prod"}', '{env="prod"}'),
    ],
)
def test_drops_matchers_that_match_everything(expr: str, expected: str) -> None:
    assert drop_match_all_matchers(expr) == expected


def test_joins_several_targets_with_the_clause_label() -> None:
    assert combine_targets([("A", "rate(a)"), ("B", "rate(b)")]) == (
        'label_replace(rate(a), "clause", "A", "", "") or label_replace(rate(b), "clause", "B", "", "")'
    )


@pytest.mark.parametrize(
    "legends, clauses",
    [
        pytest.param(["Requests", "Errors"], ["Requests", "Errors"], id="fixed_legends"),
        pytest.param(["{{code}}", "Errors"], ["A", "Errors"], id="label_template"),
        pytest.param(["formula", "$job"], ["A", "B"], id="reserved_name_and_variable"),
        pytest.param(["Total", "Total"], ["A", "B"], id="names_that_collide"),
        pytest.param(["B", None], ["A", "B"], id="legend_that_collides_with_a_ref_id"),
    ],
)
def test_names_joined_series_by_their_fixed_legends(legends: list[str | None], clauses: list[str]) -> None:
    targets = [
        {"refId": ref_id, "expr": f"rate(metric_{ref_id.lower()}_total[5m])", "legendFormat": legend}
        for ref_id, legend in zip(["A", "B"], legends)
    ]
    dashboard = {"panels": [{"id": 1, "type": "timeseries", "title": "Traffic", "targets": targets}]}

    (panel,) = GrafanaDashboardParser(dashboard).parse().panels

    assert [target.clause for target in panel.targets] == clauses


@pytest.mark.parametrize(
    "expr, expected",
    [
        ('up{env=~"$env"}', 'up{env=~"(prod|dev)"}'),
        ('up{env="${env:csv}"}', 'up{env="prod,dev"}'),
        ('up{env=~"${env:pipe}"}', 'up{env=~"prod|dev"}'),
        (
            'label_replace(up{env=~"$env"}, "zone", "$1", "id", "aws:///([^/]+)/.*")',
            'label_replace(up{env=~"(prod|dev)"}, "zone", "$1", "id", "aws:///([^/]+)/.*")',
        ),
    ],
)
def test_all_without_an_all_value_uses_every_option(expr: str, expected: str) -> None:
    variables = TemplateVariables.from_templating(
        [
            {
                "name": "env",
                "includeAll": True,
                "current": {"text": "All", "value": ["$__all"]},
                "options": [{"value": "$__all"}, {"value": "prod"}, {"value": "dev"}],
            }
        ]
    )
    substitution = variables.substitute(expr)
    assert (substitution.text, substitution.unresolved) == (expected, ())


def test_live_variable_queries_get_the_saved_values_of_other_variables() -> None:
    variables = TemplateVariables.from_templating(
        [
            {"name": "window", "type": "interval", "current": {"value": "5m"}},
            {"name": "env", "type": "custom", "query": "prod,dev", "current": {"value": "prod"}},
            {
                "name": "job",
                "type": "query",
                "query": 'query_result(rate(up{env="$env"}[$window]))',
                "current": {"value": "api"},
            },
        ]
    )

    queries = {definition.name: definition.query for definition in variables.definitions()}
    assert queries["job"] == 'query_result(rate(up{env="$env"}[5m]))'


@pytest.mark.parametrize("regex", ["/api-(.*)/i", '/deployment="(?<text>[^"]+)"/'])
def test_imported_variable_regex_stays_live(regex: str) -> None:
    variables = TemplateVariables.from_templating(
        [{"name": "job", "type": "query", "query": "label_values(job)", "regex": regex, "current": {}}]
    )

    assert [definition.regex for definition in variables.definitions()] == [regex]


@pytest.mark.parametrize(
    "expr, all_value",
    [('up{job=~"$job"}', "api\\\\..*"), ("up{job=~`$job`}", "api\\..*")],
)
def test_an_all_value_keeps_its_grafana_text(expr: str, all_value: str) -> None:
    variables = TemplateVariables.from_templating(
        [{"name": "job", "type": "custom", "query": "a,b", "allValue": all_value, "current": {"value": "$__all"}}]
    )

    assert variables.substitute(expr).text == expr.replace("$job", all_value)
    assert variables.definitions() == []


def test_a_panel_that_formats_a_listed_all_keeps_the_saved_values() -> None:
    variables = TemplateVariables.from_templating(
        [{"name": "env", "type": "custom", "query": "prod,dev", "includeAll": True, "current": {"value": "$__all"}}]
    )

    assert variables.template('up{env="${env:csv}"}') is None
    assert variables.template('up{env=~"$env"}') == 'up{env=~"$env"}'


def test_a_listed_all_matches_only_the_listed_values() -> None:
    variables = TemplateVariables.from_templating(
        [{"name": "env", "type": "custom", "query": "prod,dev", "includeAll": True, "current": {"value": "$__all"}}]
    )

    assert [definition.allValue for definition in variables.definitions()] == ["(prod|dev)"]


@pytest.mark.parametrize(
    "item",
    [
        pytest.param(
            {"name": "env", "type": "custom", "query": "a.b,c", "includeAll": True, "current": {"value": "$__all"}},
            id="listed_all_with_regex_syntax",
        ),
        pytest.param(
            {"name": "job", "type": "query", "query": 'label_values(up{env="prod"}, job)', "includeAll": True},
            id="query_all_that_filters_its_options",
        ),
        pytest.param(
            {"name": "job", "type": "query", "query": "label_values(job)", "regex": "api-.*", "includeAll": True},
            id="query_all_with_a_regex",
        ),
        pytest.param(
            {"name": "job", "type": "query", "query": "query_result(rate(up[$__rate_interval]))"},
            id="range_macro",
        ),
        pytest.param(
            {"name": "job", "type": "query", "query": "query_result(" + "x" * 10_000 + ")"},
            id="query_over_the_api_limit",
        ),
        pytest.param({"name": "env", "type": "custom", "query": "a," + "b" * 1025}, id="value_over_the_api_limit"),
        pytest.param({"name": "e" * 129, "type": "textbox", "query": "prod"}, id="name_over_the_api_limit"),
        pytest.param(
            {"name": "job", "type": "query", "query": "label_values(job)", "regex": "/^api-(?!test).*$/"},
            id="regex_that_re2_cannot_run",
        ),
        pytest.param(
            {"name": "pod", "type": "query", "query": 'label_values({app="api"}, pod)', "datasource": "Loki"},
            id="other_datasource",
        ),
        pytest.param({"name": "job", "type": "textbox", "query": "api-.*"}, id="text_box_regex"),
        pytest.param(
            {"name": "job", "type": "query", "query": "label_values(job)", "regex": "a" * 1025},
            id="regex_over_the_api_limit",
        ),
        pytest.param(
            {"name": "job", "type": "query", "query": "label_values(job)", "regex": "/([^,]+)/g"},
            id="regex_with_the_global_flag",
        ),
        pytest.param(
            {"name": "job", "type": "query", "query": "label_values(job)", "regex": "/^${env}-(.*)$/"},
            id="regex_with_a_variable",
        ),
    ],
)
def test_variables_that_cannot_stay_live_keep_their_saved_values(item: dict[str, Any]) -> None:
    datasource_type = lambda datasource: "loki" if datasource == "Loki" else None  # noqa: E731
    assert TemplateVariables.from_templating([item], datasource_type).definitions() == []


def test_a_text_box_regex_stays_a_regex() -> None:
    variables = TemplateVariables.from_templating([{"name": "job", "type": "textbox", "query": "api-.*"}])

    assert variables.substitute('up{job=~"$job"}').text == 'up{job=~"api-.*"}'


def test_a_variable_whose_query_cannot_resolve_stays_static() -> None:
    variables = TemplateVariables.from_templating(
        [
            {"name": "window", "type": "interval", "current": {}},
            {"name": "job", "type": "query", "query": "query_result(rate(up[$window]))", "current": {"value": "a"}},
            {"name": "pod", "type": "query", "query": 'label_values(up{job="$job"}, pod)', "current": {"value": "b"}},
        ]
    )

    assert [(definition.name, definition.query) for definition in variables.definitions()] == [
        ("pod", 'label_values(up{job="a"}, pod)')
    ]
    assert variables.template('up{job="$job"}') is None


def test_a_query_that_saved_values_would_make_too_long_stays_static() -> None:
    big = {"name": "big", "type": "interval", "current": {"value": ["x" * 1000] * 20}}
    job = {"name": "job", "type": "query", "query": 'label_values(up{a=~"$big"}, b)', "current": {"value": "a"}}

    assert TemplateVariables.from_templating([big, job]).definitions() == []


def test_the_size_bound_counts_both_escapes() -> None:
    dots = {"name": "dots", "type": "interval", "current": {"value": "." * 1000}}
    query = "label_values(up{" + ", ".join(f'l{index}=~"$dots"' for index in range(4)) + "}, b)"
    job = {"name": "job", "type": "query", "query": query, "current": {"value": "a"}}

    assert TemplateVariables.from_templating([dots, job]).definitions() == []


def test_a_custom_list_reads_grafana_text_and_value_items() -> None:
    variables = TemplateVariables.from_templating(
        [{"name": "env", "type": "custom", "query": "Production : prod, Development : dev, a\\,b", "current": {}}]
    )

    assert [definition.customValues for definition in variables.definitions()] == [["prod", "dev", "a,b"]]


def test_a_custom_list_too_large_for_the_api_stays_static() -> None:
    query = "a," + "b" * 5_000_000
    started = time.monotonic()

    variables = TemplateVariables.from_templating([{"name": "env", "type": "custom", "query": query, "current": {}}])

    assert variables.definitions() == []
    assert time.monotonic() - started < 1


def test_a_long_custom_list_item_parses_in_linear_time() -> None:
    item = "a" + " " * 200_000 + "b"
    started = time.monotonic()

    TemplateVariables.from_templating([{"name": "env", "type": "custom", "query": f"x, {item}, y", "current": {}}])

    assert time.monotonic() - started < 1


def test_only_the_first_variables_stay_live() -> None:
    items = [{"name": f"v{index}", "type": "custom", "query": "a,b", "current": {"value": "a"}} for index in range(60)]

    assert len(TemplateVariables.from_templating(items).definitions()) == 50


@pytest.mark.parametrize(
    "items",
    [
        pytest.param(
            [{"name": "job", "type": "query", "query": 'label_values(up{job="$job"}, job)', "current": {"value": "a"}}],
            id="self_reference",
        ),
        pytest.param(
            [
                {"name": "a", "type": "query", "query": 'label_values(up{b="$b"}, a)', "current": {"value": "x"}},
                {"name": "b", "type": "query", "query": 'label_values(up{a="$a"}, b)', "current": {"value": "y"}},
            ],
            id="two_variable_loop",
        ),
    ],
)
def test_variables_in_a_loop_stay_static(items: list[dict[str, Any]]) -> None:
    parent = items[0]
    query = f'label_values(up{{job="${parent["name"]}"}}, pod)'
    pod = {"name": "pod", "type": "query", "query": query, "current": {"value": "p"}}

    definitions = TemplateVariables.from_templating([*items, pod]).definitions()

    saved = parent["current"]["value"]
    assert [(definition.name, definition.query) for definition in definitions] == [
        ("pod", f'label_values(up{{job="{saved}"}}, pod)')
    ]


def test_a_long_chain_of_unresolvable_variables_stays_static() -> None:
    chain = [
        {"name": f"v{index}", "type": "query", "query": f'label_values(up{{x="$v{index + 1}"}}, y)'}
        for index in range(2000)
    ]

    assert TemplateVariables.from_templating(chain).definitions() == []


@pytest.mark.parametrize(
    "color, token",
    [
        ("dark-green", "success"),
        ("#F2495C", "danger"),
        ("rgb(250, 222, 42)", "warning"),
        ("#5794F2", "blue"),
        ("#808080", "data-color-1"),
        ("transparent", "data-color-1"),
    ],
)
def test_maps_colors_to_theme_tokens(color: str, token: str) -> None:
    assert map_color(color) == token


@pytest.mark.parametrize(
    "color, token",
    [
        ("warning", "warning"),
        ("data-color-3", "data-color-3"),
        ("orange", "warning"),
        ("chartreuse", "data-color-1"),
    ],
)
def test_a_threshold_stores_a_theme_token(color: str, token: str) -> None:
    assert Threshold(color=color, value=0).color == token


def test_base_threshold_sits_below_every_other_step() -> None:
    assert map_thresholds([{"color": "red", "value": None}, {"color": "green", "value": 10}]) == [
        Threshold(color="danger", value=9),
        Threshold(color="success", value=10),
    ]


def test_an_unknown_unit_is_dropped_with_a_note() -> None:
    assert map_unit("lengthmm") == MappedUnit(
        unit=None, note='The unit "lengthmm" is not available, so the panel shows plain numbers.'
    )


def _box(key: str, x: int, y: int, w: int, h: int) -> RequestedBox:
    return RequestedBox(key=key, layout=GridLayout(x=x, y=y, w=w, h=h), min_w=2, min_h=2)


@pytest.mark.parametrize(
    "boxes, expected",
    [
        pytest.param(
            [_box(f"s{index}", index, 0, 1, 2) for index in range(8)],
            {
                **{f"s{index}": GridLayout(x=3 * index, y=0, w=3, h=2) for index in range(4)},
                **{f"s{index}": GridLayout(x=3 * (index - 4), y=2, w=3, h=2) for index in range(4, 8)},
            },
            id="a_row_too_wide_at_the_minimum_width_wraps_evenly",
        ),
        pytest.param(
            [_box("a", 0, 0, 8, 4), _box("b", 6, 0, 6, 2)],
            {"a": GridLayout(x=0, y=0, w=7, h=4), "b": GridLayout(x=7, y=0, w=5, h=2)},
            id="an_overlapping_row_shares_the_width",
        ),
        pytest.param(
            [_box("a", 0, 0, 6, 4), _box("b", 6, 0, 6, 2), _box("c", 6, 2, 6, 2), _box("d", 3, 4, 4, 2)],
            {
                "a": GridLayout(x=0, y=0, w=6, h=4),
                "b": GridLayout(x=6, y=0, w=6, h=2),
                "c": GridLayout(x=6, y=2, w=6, h=2),
                "d": GridLayout(x=3, y=4, w=4, h=2),
            },
            id="a_layout_that_fits_keeps_its_boxes",
        ),
    ],
)
def test_screenshot_boxes_never_overlap(boxes: list[RequestedBox], expected: dict[str, GridLayout]) -> None:
    placed = place_screenshot_boxes(boxes)

    assert placed == expected
    layouts = list(placed.values())
    assert not any(_overlaps(first, second) for i, first in enumerate(layouts) for second in layouts[i + 1 :])


@pytest.mark.parametrize(
    "kept, dropped, expected",
    [
        pytest.param(
            [_box("a", 0, 0, 3, 3), _box("b", 6, 0, 3, 3)],
            [GridLayout(x=3, y=0, w=3, h=3), GridLayout(x=9, y=0, w=3, h=3)],
            {"a": GridLayout(x=0, y=0, w=6, h=3), "b": GridLayout(x=6, y=0, w=6, h=3)},
            id="a_band_that_lost_panels_shares_the_grid",
        ),
        pytest.param(
            [_box("a", 0, 0, 4, 3), _box("b", 8, 0, 4, 3)],
            [GridLayout(x=0, y=3, w=12, h=3)],
            {"a": GridLayout(x=0, y=0, w=4, h=3), "b": GridLayout(x=8, y=0, w=4, h=3)},
            id="a_band_that_lost_no_panel_keeps_its_gap",
        ),
        pytest.param(
            [_box("tall", 0, 0, 6, 6), _box("below", 6, 3, 6, 3)],
            [GridLayout(x=6, y=0, w=6, h=3)],
            {"tall": GridLayout(x=0, y=0, w=6, h=6), "below": GridLayout(x=6, y=3, w=6, h=3)},
            id="a_tile_from_another_band_keeps_both_bands",
        ),
        pytest.param(
            [_box("a", 0, 0, 4, 3), _box("b", 6, 0, 4, 3), _box("tall", 10, 0, 2, 6), _box("c", 0, 3, 4, 3)],
            [GridLayout(x=4, y=0, w=2, h=3), GridLayout(x=4, y=3, w=6, h=3)],
            {
                "a": GridLayout(x=0, y=0, w=6, h=3),
                "b": GridLayout(x=6, y=0, w=4, h=3),
                "tall": GridLayout(x=10, y=0, w=2, h=6),
                "c": GridLayout(x=0, y=3, w=10, h=3),
            },
            id="tiles_beside_a_taller_tile_still_fill_the_gaps",
        ),
        pytest.param(
            [_box("a", 4, 0, 4, 3)],
            [GridLayout(x=0, y=0, w=4, h=3)],
            {"a": GridLayout(x=0, y=0, w=8, h=3)},
            id="a_tile_widens_left_into_a_gap",
        ),
    ],
)
def test_dropped_panels_leave_no_gap(
    kept: list[RequestedBox], dropped: list[GridLayout], expected: dict[str, GridLayout]
) -> None:
    assert close_dropped_gaps(kept, dropped) == expected


@pytest.mark.parametrize(
    "unchanged, templated, edited, expected",
    [
        pytest.param(
            'median(up{job="api"})',
            'median(up{job="$job"})',
            'median(up{job="api"})',
            'median(up{job="$job"})',
            id="unchanged",
        ),
        pytest.param(
            'median(up{job="api"})',
            'median(up{job="$job"})',
            'quantile(0.5,\n  up{job="api", env="prod"})',
            'quantile(0.5,\n  up{job="$job", env="prod"})',
            id="edited_around_the_value",
        ),
        pytest.param(
            'median(up{job="api"})', 'median(up{job="$job"})', 'median(up{job="web"})', None, id="edited_value"
        ),
        pytest.param('median(up{job="api"})', 'median(up{job="$job"})', "median(up)", None, id="removed_value"),
        pytest.param(
            'up{job="api"}', 'up{job="$job"}', 'up{job="web", env="api"}', None, id="value_moved_to_another_label"
        ),
        pytest.param(
            'up{env="x"}',
            'up{job=~"$job", env="x"}',
            'sum(up{env="x"})',
            'sum(up{job=~"$job", env="x"})',
            id="all_matcher",
        ),
        pytest.param("up", 'up{job=~"$job"}', 'up{env="prod"}', None, id="all_matcher_before_an_edited_end"),
        pytest.param(
            " or ".join(['up{job="api"}'] * 400),
            " or ".join(['up{job="$job"}'] * 400),
            "sum(" + " or ".join(['up{job="api"}'] * 400) + ")",
            None,
            id="too_long",
        ),
    ],
)
def test_carry_variable_references(unchanged: str, templated: str, edited: str, expected: str | None) -> None:
    assert carry_variable_references(unchanged, templated, edited) == expected
