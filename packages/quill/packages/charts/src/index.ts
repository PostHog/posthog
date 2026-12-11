// Components
export { BarChart } from './charts/BarChart/BarChart'
export type { BarChartProps } from './charts/BarChart/BarChart'
export { FunnelChart, FUNNEL_BAND_PADDING } from './charts/FunnelChart/FunnelChart'
export type { FunnelChartConfig, FunnelChartProps, FunnelStepClickData } from './charts/FunnelChart/FunnelChart'
export { funnelConversionRate, funnelFromCounts, RATE_TO_PERCENT } from './charts/FunnelChart/funnel-data'
export type { FunnelFromCountsOptions, FunnelStepCount } from './charts/FunnelChart/funnel-data'
export { LineChart } from './charts/LineChart/LineChart'
export type { LineChartProps } from './charts/LineChart/LineChart'
export { ScatterChart } from './charts/ScatterChart/ScatterChart'
export type { ScatterChartProps } from './charts/ScatterChart/ScatterChart'
export { ScatterTooltip } from './charts/ScatterChart/ScatterTooltip'
export type { ScatterTooltipProps } from './charts/ScatterChart/ScatterTooltip'
export type {
    ScatterAreaSelection,
    ScatterAxisConfig,
    ScatterChartConfig,
    ScatterMarkerShape,
    ScatterPoint,
    ScatterPointDatum,
    ScatterSeries,
    ScatterTooltipConfig,
    ScatterTooltipContext,
} from './charts/ScatterChart/types'
export { ComboChart } from './charts/ComboChart/ComboChart'
export type { ComboChartProps } from './charts/ComboChart/ComboChart'
export { TimeSeriesLineChart } from './charts/TimeSeriesLineChart/TimeSeriesLineChart'
export type {
    ConfidenceIntervalConfig,
    MovingAverageConfig,
    TimeSeriesLineChartConfig,
    TimeSeriesLineChartProps,
    TrendLineConfig,
} from './charts/TimeSeriesLineChart/TimeSeriesLineChart'
export type { ValueLabelsConfig } from './charts/utils/use-value-labels'
export { TimeSeriesBarChart } from './charts/TimeSeriesBarChart/TimeSeriesBarChart'
export type { TimeSeriesBarChartConfig, TimeSeriesBarChartProps } from './charts/TimeSeriesBarChart/TimeSeriesBarChart'
export { TimeSeriesComboChart } from './charts/TimeSeriesComboChart/TimeSeriesComboChart'
export type {
    TimeSeriesComboChartConfig,
    TimeSeriesComboChartProps,
} from './charts/TimeSeriesComboChart/TimeSeriesComboChart'
export { Sparkline } from './charts/Sparkline/Sparkline'
export type { SparklineProps } from './charts/Sparkline/Sparkline'
export { MetricCard } from './components/MetricCard/MetricCard'
export type { MetricCardProps, ChangeColor, MetricChange } from './components/MetricCard/MetricCard'
// Headless metric helpers — the "metric engine" shared by `MetricCard` and reused by higher layers
// (quill-components' composable `Metric`) to build metric tiles on top of `Sparkline`.
export { resolveDelta } from './components/MetricCard/resolveDelta'
export type { ResolvedDelta } from './components/MetricCard/resolveDelta'
export { computeFallbackChangePercent } from './components/MetricCard/internals'
export { useAnimatedNumber } from './core/hooks/useAnimatedNumber'
export { useHoverIntent } from './components/MetricCard/useHoverIntent'

// Base chart (for building new chart types)
export { Chart } from './core/Chart'
export type { ChartProps } from './core/Chart'
export { ChartErrorBoundary } from './core/ChartErrorBoundary'
export { RadialChart } from './core/RadialChart'
export type { RadialChartProps, RadialLayoutBuilder } from './core/RadialChart'
export { DEFAULT_MARGINS } from './core/hooks/useChartMargins'

// Box plot
export { BoxPlot } from './charts/BoxPlot/BoxPlot'
export type {
    BoxPlotAdaptedMeta,
    BoxPlotClickData,
    BoxPlotConfig,
    BoxPlotProps,
    BoxPlotTooltipContext,
} from './charts/BoxPlot/BoxPlot'
export type { BoxPlotDatum, BoxPlotSeries } from './charts/BoxPlot/types'
export type { BoxRect } from './core/types'
export { BoxPlotTooltip } from './charts/BoxPlot/BoxPlotTooltip'
export type { BoxPlotTooltipProps } from './charts/BoxPlot/BoxPlotTooltip'

// Violin plot
export { ViolinPlot } from './charts/ViolinPlot/ViolinPlot'
export type {
    ViolinPlotAdaptedMeta,
    ViolinPlotConfig,
    ViolinPlotProps,
    ViolinPlotTooltipContext,
} from './charts/ViolinPlot/ViolinPlot'
export type { ViolinPlotDatum, ViolinPlotSeries, ViolinSummary } from './charts/ViolinPlot/types'
export { ViolinPlotTooltip } from './charts/ViolinPlot/ViolinPlotTooltip'
export type { ViolinPlotTooltipProps } from './charts/ViolinPlot/ViolinPlotTooltip'

// Heatmap
export { Heatmap } from './charts/Heatmap/Heatmap'
export type {
    HeatmapBrushData,
    HeatmapCellDatum,
    HeatmapCellStyle,
    HeatmapConfig,
    HeatmapProps,
    HeatmapRowMeta,
    HeatmapTooltipContext,
} from './charts/Heatmap/Heatmap'
export type { HeatmapColorScale } from './charts/Heatmap/heatmap-layout'
export type { HeatmapCellLabelFormatter } from './charts/Heatmap/HeatmapCellLabels'
export type { ShadeScale } from './core/color-utils'

// Choropleth map
export { ChoroplethMap } from './charts/ChoroplethMap/ChoroplethMap'
export type {
    ChoroplethAreaDatum,
    ChoroplethDatum,
    ChoroplethGeography,
    ChoroplethMapConfig,
    ChoroplethMapProps,
    ChoroplethTooltipContext,
} from './charts/ChoroplethMap/types'

// Slope chart
export { SlopeChart } from './charts/SlopeChart/SlopeChart'
export type {
    SlopeChartConfig,
    SlopeChartLegendConfig,
    SlopeChartProps,
    SlopeSeriesMeta,
} from './charts/SlopeChart/SlopeChart'
export { SlopeValueLabels } from './charts/SlopeChart/SlopeValueLabels'
export type { SlopeValueLabelsProps } from './charts/SlopeChart/SlopeValueLabels'
export { SlopeSeriesLabels } from './charts/SlopeChart/SlopeSeriesLabels'
export type { SlopeSeriesLabelsProps } from './charts/SlopeChart/SlopeSeriesLabels'
export { slopeLegendItems } from './charts/SlopeChart/slope-legend'

// Pie / donut
export { PieChart } from './charts/PieChart/PieChart'
export type { PieChartConfig, PieChartLegendConfig, PieChartProps } from './charts/PieChart/PieChart'
export { computePieLayout, cursorOffsetToAngle, sliceAt, defaultSliceValue } from './charts/PieChart/computePieLayout'
export type { PieLayout, PieSlice } from './charts/PieChart/computePieLayout'
export { SliceLabels } from './charts/PieChart/SliceLabels'
export type { SliceLabelsProps, SliceValueDisplay } from './charts/PieChart/SliceLabels'
export { PieTooltip } from './charts/PieChart/PieTooltip'
export type { PieTooltipProps } from './charts/PieChart/PieTooltip'
export { useRadialLayout } from './core/radial-context'
export type { RadialLayoutContextValue } from './core/radial-context'
export type { RadialSlicePayload } from './core/hooks/useRadialInteraction'

// Gauge
export { Gauge } from './charts/Gauge/Gauge'
export type { GaugeConfig, GaugeProps, GaugeTarget } from './charts/Gauge/Gauge'
export { formatGaugeBand, GaugeTooltip } from './charts/Gauge/GaugeTooltip'
export type { GaugeTooltipContext, GaugeTooltipProps, GaugeTooltipThreshold } from './charts/Gauge/GaugeTooltip'
export { resolveGaugeBounds } from './charts/Gauge/gauge-layout'
export type { GaugeBounds, GaugeThreshold, ResolveGaugeBoundsInput } from './charts/Gauge/gauge-layout'

// Proportion bar
export { ProportionBar } from './charts/ProportionBar/ProportionBar'
export type { ProportionBarConfig, ProportionBarProps } from './charts/ProportionBar/ProportionBar'

// Bar list
export { BarList } from './charts/BarList/BarList'
export type { BarListConfig, BarListProps } from './charts/BarList/BarList'
export { StackedBarList } from './charts/BarList/StackedBarList'
export type { StackedBarListConfig, StackedBarListProps } from './charts/BarList/StackedBarList'

// Flame graph
export { FlameGraph } from './charts/FlameGraph/FlameGraph'
export type {
    FlameBundleDatum,
    FlameChange,
    FlameChangeKind,
    FlameDiffConfig,
    FlameGraphConfig,
    FlameGraphProps,
    FlameHit,
    FlameNode,
    FlameNodeDatum,
    FlameTooltipContext,
} from './charts/FlameGraph/types'

// Sankey
export { SankeyChart } from './charts/SankeyChart/SankeyChart'
export type {
    SankeyChartConfig,
    SankeyChartProps,
    SankeyHighlight,
    SankeyTooltipContext,
    SankeyTooltipHit,
} from './charts/SankeyChart/types'
export type {
    SankeyChartLayout,
    SankeyLinkDatum,
    SankeyLinkInput,
    SankeyNodeAlign,
    SankeyNodeDatum,
    SankeyNodeInput,
} from './charts/SankeyChart/sankey-data'
export { MAX_SANKEY_COLUMN } from './charts/SankeyChart/sankey-data'
export { useSankeyLayout } from './charts/SankeyChart/sankey-context'
export type { SankeyLayoutContextValue } from './charts/SankeyChart/sankey-context'
export type { SankeyLastColumnLabels } from './charts/SankeyChart/sankey-labels'
// The layout engine on its own, for hosts that draw their own SVG (user paths).
export {
    sankeyCenter,
    sankeyJustify,
    sankeyLayout,
    sankeyLeft,
    sankeyLinkHorizontal,
    sankeyRight,
} from './charts/SankeyChart/sankey-layout'
export type {
    SankeyGraph,
    SankeyInputGraph,
    SankeyLayout,
    SankeyLink,
    SankeyNode,
} from './charts/SankeyChart/sankey-layout'

// Chart context (for custom overlay children)
export { useChart, useChartHover, useChartLayout } from './core/chart-context'
export type { BaseChartContext, ChartHoverContextValue, ChartLayoutContextValue } from './core/chart-context'
export type { Gutter } from './core/y-axis-gutters'

// Core types
export type {
    AxisLinesConfig,
    BarChartConfig,
    BarsConfig,
    ChartConfig,
    ChartLegendConfig,
    ChartDimensions,
    ChartDrawArgs,
    ChartMargins,
    ChartScales,
    ChartTheme,
    AreaSelectData,
    ComboChartConfig,
    CreateScalesFn,
    DateRangeZoomData,
    DragRect,
    LineChartConfig,
    PointClickData,
    ResolvedSeries,
    ResolveValueFn,
    Series,
    SeriesType,
    TimeScale,
    TooltipConfig,
    TooltipContext,
    ValueDomain,
    YAxis,
    YAxisScale,
} from './core/types'
export { DEFAULT_Y_AXIS_ID, resolveAxisLines } from './core/types'

// Theme: read a ChartTheme from quill data-viz CSS vars (with a built-in fallback palette)
export {
    ChartThemeProvider,
    themeDefaultsFromCssVars,
    themeFromCssVars,
    useChartTheme,
    useResolvedChartTheme,
    DEFAULT_CHART_COLORS,
} from './core/theme'
export { applyChartDefaults, DEFAULT_CHART_CONFIG } from './core/chart-config'
export type { ThemeFromCssOptions } from './core/theme'

// Grid and axis lines, for chart types built on the Chart core
export { drawAxes, drawGrid, resolveAxisLineColor } from './core/canvas-renderer'
export type { DrawAxesOptions, DrawGridOptions } from './core/canvas-renderer'

// Built-in tooltip (for reference or extension)
export { DefaultTooltip, type DefaultTooltipProps } from './overlays/DefaultTooltip'
// Shared tooltip surface — reuse to build custom tooltips with the quill look
export { TooltipFooter, TooltipSurface, TooltipSwatch } from './overlays/TooltipSurface'

// Optional overlays
export { ReferenceLine, ReferenceLines } from './overlays/ReferenceLine'
export type {
    ReferenceLineFillSide,
    ReferenceLineLabelPosition,
    ReferenceLineOrientation,
    ReferenceLineProps,
    ReferenceLineStroke,
    ReferenceLineStyle,
    ReferenceLineVariant,
} from './overlays/ReferenceLine'
export { ChartHoverSync } from './core/hover-sync'
export { HighlightedRange } from './overlays/HighlightedRange'
export type { HighlightedRangeProps } from './overlays/HighlightedRange'
export { ValueBand } from './overlays/ValueBand'
export type { ValueBandProps } from './overlays/ValueBand'
export { ValueLabels } from './overlays/ValueLabels'
export type { ValueLabelContext, ValueLabelFormatter, ValueLabelsProps } from './overlays/ValueLabels'
export { AxisTitles } from './overlays/AxisTitles'
export type { AxisTitlesProps } from './overlays/AxisTitles'

// Helper for adapters that need to align with the same x-axis tick selection the chart draws.
export { computeVisibleXLabels } from './overlays/AxisLabels'

export { AnomalyPointsLayer } from './overlays/AnomalyPointsLayer'
export type { AnomalyMarker } from './overlays/AnomalyPointsLayer'
export { AnnotationsOverlay } from './overlays/Annotations/AnnotationsOverlay'
export type {
    AnnotationsOverlayProps,
    AnnotationsOverlayVariant,
    AnnotationsPopoverContext,
} from './overlays/Annotations/AnnotationsOverlay'
export type { AnnotationsGroupingUnit, ChartAnnotation } from './overlays/Annotations/annotation-layout'
export { movingAverageKey } from './charts/utils/derived-series'

// Timeseries utils
export { createTooltipDateFormatter, createXAxisTickCallback } from './utils/dates'
export type { TimeInterval } from './utils/dates'
export { buildYTickFormatter } from './utils/y-formatters'
export type { YAxisFormat, YFormatterConfig } from './utils/y-formatters'
export { percentage } from './utils/format'
export type { XAxisConfig, YAxisConfig } from './utils/use-axis-formatters'
export { buildGoalLineReferenceLines, computeSeriesNonZeroMax } from './utils/goal-lines'
export type { GoalLineConfig } from './utils/goal-lines'
export { normalizeAxisLabel } from './utils/axis-labels'
export { MAX_CATEGORY_LABEL_WIDTH } from './utils/text-measure'

// Statistics helpers (used by trend-line / moving-average / confidence-interval features)
export { ciRanges, linearRegression, movingAverage, trendLine } from './utils/statistics'

// Generic UI primitives (no canvas) — composed alongside charts by adapters
export { Legend } from './components/Legend/Legend'
export type {
    LegendItem,
    LegendItemClickModifiers,
    LegendProps,
    LegendTableConfig,
    LegendValue,
} from './components/Legend/Legend'
export { ChartLegend } from './components/Legend/ChartLegend'
export type { ChartLegendProps } from './components/Legend/ChartLegend'
export { legendItemsFromSeries } from './components/Legend/legendItemsFromSeries'
export { useChartLegend, applyHiddenSeries } from './components/Legend/useChartLegend'
export type { ChartLegendRenderProps, ChartLegendState, LegendItemControls } from './components/Legend/useChartLegend'
