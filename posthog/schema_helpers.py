from typing import Any, Literal, assert_never, get_origin

from pydantic import BaseModel, RootModel, ValidationError

from posthog.schema import (
    BaseMathType,
    ChartDisplayType,
    FunnelsQuery,
    LifecycleQuery,
    PathsQuery,
    PathsV2Query,
    RetentionQuery,
    StickinessQuery,
    TrendsQuery,
)

from posthog.hogql_queries.utils.utils import series_should_be_set_to_dau
from posthog.types import InsightQueryNode


def strip_version_recursive(d):
    if not isinstance(d, dict):
        return d

    if "version" in d:
        del d["version"]

    for key, value in d.items():
        if isinstance(value, dict):
            d[key] = strip_version_recursive(value)
        elif isinstance(value, list):
            d[key] = [strip_version_recursive(item) if isinstance(item, dict) else item for item in value]

    return d


def strip_null_defaults(model: object, dumped: Any) -> Any:
    """`dumped`, the `model_dump()` of `model`, without the None values of fields whose default is None, at every depth.

    The schema models forbid unknown keys, so during a rolling deploy a worker on an older schema rejects the whole
    query when it sees a field it does not know, even one set to None. A None value on a field that defaults to None
    carries no data, so the worker rebuilds the same query without it. A None value on a field with another default
    stays, because dropping it would change the query.
    """
    if isinstance(model, RootModel):
        return strip_null_defaults(model.root, dumped)
    if isinstance(model, BaseModel) and isinstance(dumped, dict):
        fields = type(model).model_fields
        return {
            key: strip_null_defaults(getattr(model, key), item) if key in fields else item
            for key, item in dumped.items()
            if not (item is None and key in fields and fields[key].default is None)
        }
    if isinstance(model, list | tuple) and isinstance(dumped, list) and len(model) == len(dumped):
        return [strip_null_defaults(m, d) for m, d in zip(model, dumped)]
    if isinstance(model, dict) and isinstance(dumped, dict):
        return {key: strip_null_defaults(model.get(key), item) for key, item in dumped.items()}
    return dumped


def to_dict(query: BaseModel) -> dict:
    dumped = query.model_dump(exclude_none=True, exclude_defaults=True)
    dumped = strip_version_recursive(dumped)

    ###
    # Our schema is generated with `Literal` fields for type, kind, etc. These
    # are stripped by the `exclude_defaults=True` option, so we add them back in
    # here.
    for name, field_info in query.model_fields.items():
        if get_origin(field_info.annotation) == Literal:
            dumped[name] = getattr(query, name)

    if isinstance(
        query,
        (TrendsQuery | FunnelsQuery | RetentionQuery | PathsQuery | PathsV2Query | StickinessQuery | LifecycleQuery),
    ):
        insightFilterKey = filter_key_for_query(query)

        for name in query.model_fields.keys():
            if name not in dumped:
                continue

            ###
            # Frontend only settings like which graph type is displayed, that don't affect
            # the generated dataset should be removed.
            #
            # Keep this in sync with the frontend side "cleanInsightQuery" function.
            if name == "series":
                # remove frontend-only props from series
                # Only TrendsQuery, FunnelsQuery, StickinessQuery, and LifecycleQuery have series
                if hasattr(query, "series"):
                    new_series_list = []
                    for dumped_series, series in zip(dumped[name], query.series):
                        new_series = {key: value for key, value in dumped_series.items() if key != "custom_name"}
                        if (
                            isinstance(query, TrendsQuery)
                            and query.interval is not None
                            and series_should_be_set_to_dau(query.interval, series)
                        ):
                            new_series["math"] = BaseMathType.DAU
                        new_series_list.append(new_series)
                    dumped["series"] = new_series_list
            elif name == insightFilterKey:
                # Remove frontend-only props from insight filters
                # Keep this in sync with frontend/src/scenes/insights/utils/queryUtils.ts `cleanInsightQuery` method
                dumped[insightFilterKey] = {
                    key: value
                    for key, value in dumped[insightFilterKey].items()
                    if key
                    not in [
                        "showLegend",
                        "showSummaryOnDashboards",
                        "showPercentStackView",
                        "stackBreakdownValues",
                        "showValuesOnSeries",
                        "aggregationAxisFormat",
                        "aggregationAxisPrefix",
                        "aggregationAxisPostfix",
                        "decimalPlaces",
                        "xAxisLabel",
                        "yAxisLabel",
                        "layout",
                        "toggledLifecycles",
                        "showLabelsOnSeries",
                        "showMean",
                        "meanRetentionCalculation",
                        "yAxisScaleType",
                        "yAxisStartAtZero",
                        "yAxisMin",
                        "yAxisMax",
                        "hiddenLegendIndexes",
                        "hiddenLegendBreakdowns",
                        "resultCustomizations",
                        "resultCustomizationBy",
                        "goalLines",
                        "dashboardDisplay",
                        "showConfidenceIntervals",
                        "confidenceLevel",
                        "showTrendLines",
                        "showMeanLine",
                        "showMovingAverage",
                        "movingAverageIntervals",
                        "stacked",
                        "detailedResultsAggregationType",
                        "excludeBoxPlotOutliers",
                        "showAnnotations",
                        "annotationsScope",
                        "annotationsStyle",
                        "showFullUrls",
                        "selectedInterval",
                        "funnelStepReference",
                        "breakdownSorting",
                        "legendPosition",
                        "chartStyle",
                    ]
                }

                for key in ("targetEntity", "returningEntity"):
                    if key in dumped[insightFilterKey] and "uuid" in dumped[insightFilterKey][key]:
                        del dumped[insightFilterKey][key]["uuid"]

                # use a canonical value for each display category
                if "display" in dumped[insightFilterKey]:
                    canonical_display = grouped_chart_display_types(dumped[insightFilterKey]["display"])
                    if canonical_display == ChartDisplayType.ACTIONS_LINE_GRAPH:
                        del dumped[insightFilterKey]["display"]  # default value, remove
                    else:
                        dumped[insightFilterKey]["display"] = canonical_display

            ###
            # Remove empty nested models, so that empty and not existing models serialize to the same json.
            filterKeys = [insightFilterKey, "breakdownFilter", "dateRange"]
            if name in filterKeys and len(dumped[name]) == 0:
                del dumped[name]

    return dumped


def filter_key_for_query(node: InsightQueryNode) -> str:
    if isinstance(node, TrendsQuery):
        return "trendsFilter"
    elif isinstance(node, FunnelsQuery):
        return "funnelsFilter"
    elif isinstance(node, RetentionQuery):
        return "retentionFilter"
    elif isinstance(node, PathsQuery):
        return "pathsFilter"
    elif isinstance(node, PathsV2Query):
        return "pathsV2Filter"
    elif isinstance(node, StickinessQuery):
        return "stickinessFilter"
    elif isinstance(node, LifecycleQuery):
        return "lifecycleFilter"
    else:
        raise ValidationError(f"Expected an insight node, got {node.__name__}")


# keep in sync with frontend/src/scenes/insights/utils/queryUtils.ts `groupedChartDisplayTypes` object
def grouped_chart_display_types(display: ChartDisplayType) -> ChartDisplayType:
    match display:
        case (
            ChartDisplayType.ACTIONS_LINE_GRAPH
            | ChartDisplayType.ACTIONS_AREA_GRAPH
            | ChartDisplayType.ACTIONS_BAR
            | ChartDisplayType.ACTIONS_UNSTACKED_BAR
            | ChartDisplayType.ACTIONS_STACKED_BAR
            | ChartDisplayType.TWO_DIMENSIONAL_HEATMAP
            | ChartDisplayType.SCATTER_PLOT
            | ChartDisplayType.METRIC
        ):
            # standard time series
            return ChartDisplayType.ACTIONS_LINE_GRAPH

        case ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE:
            # cumulative time series
            return ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE

        case (
            ChartDisplayType.ACTIONS_BAR_VALUE
            | ChartDisplayType.BOLD_NUMBER
            | ChartDisplayType.ACTIONS_PIE
            | ChartDisplayType.ACTIONS_DONUT
            | ChartDisplayType.ACTIONS_PROPORTION_BAR
            | ChartDisplayType.ACTIONS_TABLE
        ):
            # total value
            return ChartDisplayType.ACTIONS_BAR_VALUE

        case ChartDisplayType.WORLD_MAP:
            # separate: different breakdown limit (250)
            return ChartDisplayType.WORLD_MAP

        case ChartDisplayType.CALENDAR_HEATMAP:
            # separate runner
            return ChartDisplayType.CALENDAR_HEATMAP

        case ChartDisplayType.BOX_PLOT:
            # separate runner
            return ChartDisplayType.BOX_PLOT

        case ChartDisplayType.SLOPE_GRAPH:
            # separate runner — only the two range endpoints, cached on its own key
            return ChartDisplayType.SLOPE_GRAPH

        case ChartDisplayType.AUTO:
            return ChartDisplayType.AUTO

        case _:
            assert_never(display)
