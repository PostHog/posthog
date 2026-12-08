// TODO(2026-11-27): Replace with quill once it can; the app does not mount quill's ToastProvider yet.
// oxlint-disable-next-line no-restricted-imports
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { downloadFile } from 'lib/utils/dom'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { slugify } from 'lib/utils/strings'

import type { MenuAction } from '../../menu/menuAction'
import type { RunQuery } from '../../query/queryTypes'
import { type PanelEditorProps, type PanelType, type PanelMenuContext, definePanel } from '../core/panelDefinition'
import { type ContentPanel } from '../core/panelSchema'
import { PanelLoading } from '../core/PanelView'
import { type ChartClickAction, DEFAULT_CHART_CLICK_ACTIONS } from './chartClick'
import { chartMenuActions } from './chartMenuActions'
import { type ChartBackgroundColor, ChartPanel, hasNoTimes, hasNoValues } from './ChartPanel'
import { ChartSampleData } from './ChartSampleData'
import { type ChartConfig, chartSpec } from './chartSpec'
import {
    calendarFromFrames,
    categoriesFromFrames,
    countryValuesFromFrames,
    hasNoScatterAxis,
    hasSlopeEnds,
} from './data/frameShapes'
import { framesToCsv } from './data/framesToCsv'
import { RETENTION_SAMPLE_FRAMES, WORLD_MAP_SAMPLE_FRAMES } from './data/sampleFrames'
import { shownFramesOf } from './shownFrames'
import { AreaLoading } from './viz/area/AreaLoading'
import { areaSpec } from './viz/area/areaSpec'
import { BarLoading } from './viz/bar/BarLoading'
import { barSpec } from './viz/bar/barSpec'
import { BarListLoading } from './viz/barList/BarListLoading'
import { barListSpec } from './viz/barList/barListSpec'
import { BigNumberLoading } from './viz/bigNumber/BigNumberLoading'
import { bigNumberSpec } from './viz/bigNumber/bigNumberSpec'
import { BoxPlotLoading } from './viz/boxPlot/BoxPlotLoading'
import { boxPlotSpec } from './viz/boxPlot/boxPlotSpec'
import { CALENDAR_HEATMAP_SAMPLE_FRAMES, calendarHeatmapSpec } from './viz/calendarHeatmap/calendarHeatmapSpec'
import { comboSpec } from './viz/combo/comboSpec'
import { donutSpec } from './viz/donut/donutSpec'
import { FlameGraphLoading } from './viz/flameGraph/FlameGraphLoading'
import { flameGraphSpec } from './viz/flameGraph/flameGraphSpec'
import { FunnelLoading } from './viz/funnel/FunnelLoading'
import { funnelSpec } from './viz/funnel/funnelSpec'
import { GaugeLoading } from './viz/gauge/GaugeLoading'
import { gaugeSpec } from './viz/gauge/gaugeSpec'
import { HeatmapLoading } from './viz/heatmap/HeatmapLoading'
import { heatmapSpec } from './viz/heatmap/heatmapSpec'
import { LineLoading } from './viz/line/LineLoading'
import { lineSpec } from './viz/line/lineSpec'
import { MetricLoading } from './viz/metric/MetricLoading'
import { metricSpec } from './viz/metric/metricSpec'
import { ThresholdsEditor } from './viz/metric/ThresholdsEditor'
import { PieLoading } from './viz/pie/PieLoading'
import { pieSpec } from './viz/pie/pieSpec'
import { ProportionLoading } from './viz/proportion/ProportionLoading'
import { proportionSpec } from './viz/proportion/proportionSpec'
import { hasNoCohorts } from './viz/retention/retentionGrid'
import { RetentionLoading } from './viz/retention/RetentionLoading'
import { retentionSpec } from './viz/retention/retentionSpec'
import { SankeyLoading } from './viz/sankey/SankeyLoading'
import { sankeySpec } from './viz/sankey/sankeySpec'
import { ScatterLoading } from './viz/scatter/ScatterLoading'
import { scatterSpec } from './viz/scatter/scatterSpec'
import { SlopeLoading } from './viz/slope/SlopeLoading'
import { slopeSpec } from './viz/slope/slopeSpec'
import { tableSpec } from './viz/table/tableSpec'
import { WorldMapLoading } from './viz/worldMap/WorldMapLoading'
import { worldMapSpec } from './viz/worldMap/worldMapSpec'
import { type ChartStates, type VizDefinition, defineViz } from './vizTypes'

// Each kind of chart loads its drawing code the first time a tile draws it, so a page fetches only the kinds it shows.
const MetricViz = lazyWithRetry(() =>
    import('./viz/metric/MetricViz').then((module) => ({ default: module.MetricViz }))
)
const BigNumberViz = lazyWithRetry(() =>
    import('./viz/bigNumber/BigNumberViz').then((module) => ({ default: module.BigNumberViz }))
)
const LineViz = lazyWithRetry(() => import('./viz/line/LineViz').then((module) => ({ default: module.LineViz })))
const BarViz = lazyWithRetry(() => import('./viz/bar/BarViz').then((module) => ({ default: module.BarViz })))
const AreaViz = lazyWithRetry(() => import('./viz/area/AreaViz').then((module) => ({ default: module.AreaViz })))
const ComboViz = lazyWithRetry(() => import('./viz/combo/ComboViz').then((module) => ({ default: module.ComboViz })))
const PieViz = lazyWithRetry(() => import('./viz/pie/PieViz').then((module) => ({ default: module.PieViz })))
const DonutViz = lazyWithRetry(() => import('./viz/donut/DonutViz').then((module) => ({ default: module.DonutViz })))
const CalendarHeatmapViz = lazyWithRetry(() =>
    import('./viz/calendarHeatmap/CalendarHeatmapViz').then((module) => ({ default: module.CalendarHeatmapViz }))
)
const TableViz = lazyWithRetry(() => import('./viz/table/TableViz').then((module) => ({ default: module.TableViz })))
const BarListViz = lazyWithRetry(() =>
    import('./viz/barList/BarListViz').then((module) => ({ default: module.BarListViz }))
)
const ProportionViz = lazyWithRetry(() =>
    import('./viz/proportion/ProportionViz').then((module) => ({ default: module.ProportionViz }))
)
const FunnelViz = lazyWithRetry(() =>
    import('./viz/funnel/FunnelViz').then((module) => ({ default: module.FunnelViz }))
)
const GaugeViz = lazyWithRetry(() => import('./viz/gauge/GaugeViz').then((module) => ({ default: module.GaugeViz })))
const HeatmapViz = lazyWithRetry(() =>
    import('./viz/heatmap/HeatmapViz').then((module) => ({ default: module.HeatmapViz }))
)
const ScatterViz = lazyWithRetry(() =>
    import('./viz/scatter/ScatterViz').then((module) => ({ default: module.ScatterViz }))
)
const BoxPlotViz = lazyWithRetry(() =>
    import('./viz/boxPlot/BoxPlotViz').then((module) => ({ default: module.BoxPlotViz }))
)
const SlopeViz = lazyWithRetry(() => import('./viz/slope/SlopeViz').then((module) => ({ default: module.SlopeViz })))
const SankeyViz = lazyWithRetry(() =>
    import('./viz/sankey/SankeyViz').then((module) => ({ default: module.SankeyViz }))
)
const RetentionViz = lazyWithRetry(() =>
    import('./viz/retention/RetentionViz').then((module) => ({ default: module.RetentionViz }))
)
const FlameGraphViz = lazyWithRetry(() =>
    import('./viz/flameGraph/FlameGraphViz').then((module) => ({ default: module.FlameGraphViz }))
)
const WorldMapViz = lazyWithRetry(() =>
    import('./viz/worldMap/WorldMapViz').then((module) => ({ default: module.WorldMapViz }))
)
const ChartEditor = lazyWithRetry(() =>
    import('./editor/ChartEditor').then((module) => ({ default: module.ChartEditor }))
)

/** The kinds of chart that ship with dashboards v2, in add menu order. Every chart panel can draw them. */
export const DEFAULT_VIZ_TYPES: VizDefinition[] = [
    defineViz({
        ...metricSpec,
        Component: MetricViz,
        Loading: MetricLoading,
        optionEditors: { thresholds: ThresholdsEditor },
    }),
    defineViz({
        ...bigNumberSpec,
        Component: BigNumberViz,
        Loading: BigNumberLoading,
        optionEditors: { thresholds: ThresholdsEditor },
    }),
    defineViz({ ...lineSpec, Component: LineViz, Loading: LineLoading, isEmpty: hasNoTimes }),
    defineViz({
        ...barSpec,
        Component: BarViz,
        Loading: BarLoading,
        // Horizontal bars draw categories, which have no time field.
        isEmpty: (frames, options) =>
            options.orientation === 'horizontal' ? categoriesFromFrames(frames).length === 0 : hasNoTimes(frames),
    }),
    defineViz({ ...areaSpec, Component: AreaViz, Loading: AreaLoading, isEmpty: hasNoTimes }),
    defineViz({ ...comboSpec, Component: ComboViz, Loading: BarLoading, isEmpty: hasNoTimes }),
    defineViz({ ...pieSpec, Component: PieViz, Loading: PieLoading }),
    defineViz({ ...donutSpec, Component: DonutViz, Loading: PieLoading }),
    defineViz({ ...barListSpec, Component: BarListViz, Loading: BarListLoading }),
    defineViz({ ...tableSpec, Component: TableViz, Loading: BarListLoading }),
    defineViz({ ...proportionSpec, Component: ProportionViz, Loading: ProportionLoading }),
    defineViz({ ...funnelSpec, Component: FunnelViz, Loading: FunnelLoading }),
    defineViz({ ...gaugeSpec, Component: GaugeViz, Loading: GaugeLoading }),
    defineViz({ ...heatmapSpec, Component: HeatmapViz, Loading: HeatmapLoading, isEmpty: hasNoTimes }),
    defineViz({
        ...calendarHeatmapSpec,
        Component: CalendarHeatmapViz,
        Loading: HeatmapLoading,
        isEmpty: (frames) => calendarFromFrames(frames, 'sunday') === null,
        sampleFrames: CALENDAR_HEATMAP_SAMPLE_FRAMES,
    }),
    defineViz({ ...scatterSpec, Component: ScatterViz, Loading: ScatterLoading, isEmpty: hasNoScatterAxis }),
    defineViz({ ...boxPlotSpec, Component: BoxPlotViz, Loading: BoxPlotLoading }),
    defineViz({ ...slopeSpec, Component: SlopeViz, Loading: SlopeLoading, isEmpty: (frames) => !hasSlopeEnds(frames) }),
    defineViz({ ...sankeySpec, Component: SankeyViz, Loading: SankeyLoading }),
    defineViz({ ...flameGraphSpec, Component: FlameGraphViz, Loading: FlameGraphLoading }),
    defineViz({
        ...retentionSpec,
        Component: RetentionViz,
        Loading: RetentionLoading,
        isEmpty: hasNoCohorts,
        sampleFrames: RETENTION_SAMPLE_FRAMES,
    }),
    defineViz({
        ...worldMapSpec,
        Component: WorldMapViz,
        Loading: WorldMapLoading,
        isEmpty: (frames) => countryValuesFromFrames(frames).size === 0,
        sampleFrames: WORLD_MAP_SAMPLE_FRAMES,
    }),
]

// The data the chart drew, so it matches the chart whatever runner, time range and filters gave it.
function csvOf(panel: ContentPanel<ChartConfig>, delimiter?: ',' | '\t'): string | null {
    const frames = shownFramesOf(panel)
    if (!frames || hasNoValues(frames)) {
        lemonToast.warning('This chart has no data to export.')
        return null
    }
    return framesToCsv(frames, delimiter)
}

function downloadCsv(panel: ContentPanel<ChartConfig>): void {
    const csv = csvOf(panel)
    if (csv !== null) {
        downloadFile(new File([csv], `${slugify(panel.title ?? '') || 'chart'}.csv`, { type: 'text/csv' }))
    }
}

function copyCsv(panel: ContentPanel<ChartConfig>): void {
    const csv = csvOf(panel, '\t')
    if (csv !== null) {
        void copyToClipboard(csv, 'chart data')
    }
}

// CSV joins the image formats under the tile's `download` and `copy` entries, so a tile has one entry for each.
function withCsv(action: MenuAction, panel: ContentPanel<ChartConfig>): MenuAction {
    const csv = { label: '.csv', section: 'Data', disabledReason: null }
    if (action.key === 'download' && action.submenu) {
        const download = { ...csv, key: 'csv', dataAttr: 'dashboard-v2-chart-download-csv' }
        return { ...action, submenu: [...action.submenu, { ...download, onSelect: () => downloadCsv(panel) }] }
    }
    if (action.key === 'copy' && action.submenu) {
        const copy = { ...csv, key: 'csv', dataAttr: 'dashboard-v2-chart-copy-csv' }
        return { ...action, submenu: [...action.submenu, { ...copy, onSelect: () => copyCsv(panel) }] }
    }
    return action
}

// A host's `states` replace the built-in kinds' own states, but not those of the host's own kinds.
function withExtraVizTypes(extra: VizDefinition[], states: ChartStates | undefined): VizDefinition[] {
    const builtIn = DEFAULT_VIZ_TYPES.map(
        (viz) => extra.find((candidate) => candidate.type === viz.type) ?? (states ? { ...viz, ...states } : viz)
    )
    return [...builtIn, ...extra.filter((viz) => !DEFAULT_VIZ_TYPES.some((known) => known.type === viz.type))]
}

/**
 * The chart panel type. It can draw every built-in kind of chart, so a dashboard saved by another host still renders.
 * - `extraVizTypes` adds a host's own kinds of chart, or replaces a built-in kind of the same type.
 * - `runQuery` runs each chart's query. The host supplies it, so the dashboard never fetches data itself.
 * - `states` sets the loading, empty, error and sample data states for every chart, unless one of the host's own kinds sets its own.
 * - `sampleData` draws every chart from made-up data and runs no queries, such as in a project with no events yet.
 * - `backgroundColor` colors a chart's tile from the data it drew, such as red while a number is past its limit. It wins
 *   over the color a person picked.
 * - `menuActions` gets every chart's menu, with the chart's own entries added, so the host can add entries such as
 *   "Open in traces" or remove ones it does not want.
 * - `editor` gives every chart tile an Edit button. It opens a panel beside the dashboard where a person changes the
 *   kind of chart and its options.
 */
export function createChartPanel({
    extraVizTypes = [],
    runQuery,
    states,
    sampleData = false,
    backgroundColor,
    menuActions,
    editor = false,
    clickActions = DEFAULT_CHART_CLICK_ACTIONS,
    defaultClick,
}: {
    extraVizTypes?: VizDefinition[]
    runQuery?: RunQuery
    states?: ChartStates
    sampleData?: boolean
    backgroundColor?: ChartBackgroundColor
    menuActions?: (actions: MenuAction[], context: PanelMenuContext<ChartConfig>) => MenuAction[]
    editor?: boolean
    /** What a click on a chart's item can do. Each tile picks one, all of them as a menu, or none. */
    clickActions?: ChartClickAction[]
    /** What a click does on a chart that doesn't set its own `click`: `menu` or an action's key. Left out, nothing. */
    defaultClick?: string
} = {}): PanelType {
    const vizTypes = withExtraVizTypes(extraVizTypes, states)
    // Shaped like the chart's own kind, so a tile waiting to mount or load already looks like its chart.
    function ChartLoading({ panel }: { panel: ContentPanel<ChartConfig> }): JSX.Element {
        const viz = vizTypes.find((candidate) => candidate.type === panel.config.viz.type)
        const options = viz?.optionsSchema.safeParse(panel.config.viz.options ?? {})
        const Loading = viz?.Loading ?? states?.Loading
        return Loading && options?.success ? <Loading options={options.data} /> : <PanelLoading />
    }
    function ChartSample({ panel }: { panel: ContentPanel<ChartConfig> }): JSX.Element | null {
        const viz = vizTypes.find((candidate) => candidate.type === panel.config.viz.type)
        const options = viz?.optionsSchema.safeParse(panel.config.viz.options ?? {})
        if (!viz || !options?.success) {
            return null
        }
        const SampleData = viz.SampleData ?? states?.SampleData
        if (SampleData) {
            return <SampleData options={options.data} />
        }
        const Loading = viz.Loading ?? states?.Loading ?? PanelLoading
        return <ChartSampleData viz={viz} options={options.data} Loading={Loading} />
    }
    function Chart({ panel }: { panel: ContentPanel<ChartConfig> }): JSX.Element | null {
        if (sampleData) {
            return <ChartSample panel={panel} />
        }
        return (
            <ChartPanel
                panel={panel}
                vizTypes={vizTypes}
                runQuery={runQuery}
                states={states}
                backgroundColor={backgroundColor}
                clickActions={clickActions}
                defaultClick={defaultClick}
            />
        )
    }
    function Editor({ panel, setConfig }: PanelEditorProps<ChartConfig>): JSX.Element {
        return <ChartEditor panel={panel} setConfig={setConfig} vizTypes={vizTypes} />
    }
    const firstType = vizTypes.find((viz) => viz.type === 'line')?.type ?? vizTypes[0]?.type ?? 'line'
    return definePanel<ChartConfig, 'chart'>({
        ...chartSpec(vizTypes),
        addTileOptions: [
            {
                label: 'Chart',
                // TODO(2026-11-23): Replace this hardcoded query with one the person picks when they add the tile.
                // The query is temporary. It gives the add menu a panel to insert before a query picker exists.
                create: () => ({
                    type: 'chart',
                    title: 'New chart',
                    config: {
                        query: { language: 'hogql', query: 'select count() from events' },
                        viz: { type: firstType },
                    },
                }),
            },
        ],
        Component: Chart,
        Loading: ChartLoading,
        Editor: editor ? Editor : undefined,
        menuActions: (actions, context) => {
            // Without a runner the chart draws no data, or made-up data, so there is nothing to export.
            const offersCsv = !!runQuery && !sampleData
            const withChart = [
                ...(offersCsv ? actions.map((action) => withCsv(action, context.panel)) : actions),
                ...chartMenuActions(vizTypes, context, clickActions, defaultClick),
            ]
            return menuActions ? menuActions(withChart, context) : withChart
        },
    })
}
