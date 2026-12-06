import { z } from 'zod'

import { BREAKDOWN_FILTER_TYPE } from '../../filters/breakdown/breakdownFilterSpec'
import type { AppliedFilter } from '../../filters/filtersContext'
import { type FilterSpec, findFilterKind } from '../../filters/filterSpec'
import { timeRangeSchema, type TimeRange } from '../../filters/time/timeRangeSchema'
import { type PanelQuery, panelQuerySchema } from '../../query/querySchema'
import type { QueryRequest } from '../../query/queryTypes'
import { UNKNOWN_PANEL_SIZE, type PanelSpec } from '../core/panelSpec'
import { areaSpec } from './viz/area/areaSpec'
import { barSpec } from './viz/bar/barSpec'
import { barListSpec } from './viz/barList/barListSpec'
import { bigNumberSpec } from './viz/bigNumber/bigNumberSpec'
import { boxPlotSpec } from './viz/boxPlot/boxPlotSpec'
import { comboSpec } from './viz/combo/comboSpec'
import { flameGraphSpec } from './viz/flameGraph/flameGraphSpec'
import { funnelSpec } from './viz/funnel/funnelSpec'
import { gaugeSpec } from './viz/gauge/gaugeSpec'
import { heatmapSpec } from './viz/heatmap/heatmapSpec'
import { lineSpec } from './viz/line/lineSpec'
import { metricSpec } from './viz/metric/metricSpec'
import { pieSpec } from './viz/pie/pieSpec'
import { proportionSpec } from './viz/proportion/proportionSpec'
import { retentionSpec } from './viz/retention/retentionSpec'
import { sankeySpec } from './viz/sankey/sankeySpec'
import { scatterSpec } from './viz/scatter/scatterSpec'
import { slopeSpec } from './viz/slope/slopeSpec'
import { tableSpec } from './viz/table/tableSpec'
import type { VizSpec } from './vizTypes'

/** One of the queries a chart draws together, such as a latency series next to the deploys that explain it. */
export type ChartTarget = {
    refId: string
    query: PanelQuery
    /** Names each series the query returns. `{{label}}` is replaced with that series' value of `label`. */
    legend?: string
    project?: number
}

export type ChartConfig = {
    query?: PanelQuery
    targets?: ChartTarget[]
    /** The id of the project the chart's queries read. Left out, the project of the page that shows the dashboard. */
    project?: number
    /** How the result is drawn. Changing it never changes the data. */
    viz: { type: string; options?: unknown }
    /** Overrides the time range around the chart, such as the dashboard's. */
    timeOverride?: TimeRange
    /** @deprecated Documents saved before the rename say `time`. Read `chartTimeOverride`, never this. */
    time?: TimeRange
    /** Kinds of filter around the chart that it ignores, such as `breakdown` on a single number. */
    ignoredFilterTypes?: string[]
    /** Filters the chart always applies. They stack onto the filters around it, or replace them with `replace`. */
    filterOverrides?: ChartFilterOverrides
    /** What a click on one of the chart's items does: `menu` lists every click action, an action's key runs that one, `none` nothing. Left out, the host's `defaultClick`. */
    click?: string
    /** The property a clicked item's label is a value of, such as `$device_type`, for a query that doesn't say, like SQL. */
    clickProperty?: string
}

export type ChartFilterOverrides = {
    replace?: boolean
    values: { type: string; config?: unknown; value: unknown }[]
}

export function chartTimeOverride(config: ChartConfig): TimeRange | undefined {
    return config.timeOverride ?? config.time
}

// A saved board is not checked filter by filter when it loads, so an override no kind accepts is dropped where it
// applies. A host with no filter kinds accepts none, so nothing unchecked ever reaches a query.
function acceptsOverride(kinds: FilterSpec[], filter: ChartFilterOverrides['values'][number]): boolean {
    const kind = findFilterKind(kinds, filter.type)
    return (
        !!kind && kind.configSchema.safeParse(filter.config).success && kind.valueSchema.safeParse(filter.value).success
    )
}

/** How many of a chart's own filters `chartFilters` drops because no kind in `kinds` accepts them. */
export function rejectedOverrideCount(own: ChartFilterOverrides | undefined, kinds: FilterSpec[] | undefined): number {
    return (own?.values ?? []).filter((filter) => !acceptsOverride(kinds ?? [], filter)).length
}

/** The filters a chart applies: the ones around it with its own on top, less the kinds it ignores. */
export function chartFilters(
    surrounding: AppliedFilter[],
    own: ChartFilterOverrides | undefined,
    ignoredTypes: string[],
    kinds?: FilterSpec[]
): AppliedFilter[] {
    const accepted = (own?.values ?? []).filter((filter) => acceptsOverride(kinds ?? [], filter))
    const owned = accepted.map(({ type, config, value }, index) => ({
        id: `chart-${index}`,
        type,
        config,
        value,
    }))
    // A query takes one breakdown, so the chart's own wins over the dashboard's.
    const ownsBreakdown = owned.some((filter) => filter.type === BREAKDOWN_FILTER_TYPE)
    const kept = surrounding.filter((filter) => !(ownsBreakdown && filter.type === BREAKDOWN_FILTER_TYPE))
    const combined = own?.replace ? owned : [...kept, ...owned]
    return combined.filter((filter) => !ignoredTypes.includes(filter.type))
}

// Every target is a query the moment its tile mounts, so a cap keeps one tile from flooding the query batch.
const MAX_CHART_TARGETS = 26
const MAX_FILTER_OVERRIDES = 20

const chartTargetSchema = z.strictObject({
    // The query batch endpoint rejects a longer refId or legend, and with it every other tile's query in the batch.
    refId: z.string().min(1).max(200),
    query: panelQuerySchema,
    legend: z.string().max(1000).optional(),
    project: z.int().positive().optional(),
})

// PromQL and LogQL text carries no range, so without one around the chart the query has no window to run on.
export function hasNoOwnRange(target: ChartTarget): boolean {
    return target.query.language === 'promql' || target.query.language === 'logql'
}

export function chartTargets(config: ChartConfig): ChartTarget[] {
    if (config.targets) {
        return config.targets
    }
    return config.query ? [{ refId: 'A', query: config.query }] : []
}

const WRAPPER_KINDS = new Set(['InsightVizNode', 'DataVisualizationNode', 'DataTableNode', 'BIVisualizationNode'])

function isSqlQuery(query: PanelQuery): boolean {
    if (query.language !== 'query') {
        return query.language === 'hogql'
    }
    const node = query.query as { kind: string; source?: { kind?: string } }
    return (WRAPPER_KINDS.has(node.kind) ? node.source?.kind : node.kind) === 'HogQLQuery'
}

/** What a chart asks its runner to run, one request per target. */
export function chartRequests(
    config: ChartConfig,
    viz: Pick<VizSpec, 'queryFormat'>,
    time: TimeRange | undefined,
    filters: AppliedFilter[]
): QueryRequest[] {
    // Filters are left out when empty, so a chart's cached result from before any filter existed still matches.
    return chartTargets(config).map(({ query, legend, project = config.project }) => ({
        query,
        time,
        ...(project ? { project } : {}),
        ...(legend ? { legend } : {}),
        // Other sources, such as span aggregations and retention, already return the frames their table draws.
        ...(viz.queryFormat && isSqlQuery(query) ? { format: viz.queryFormat } : {}),
        ...(filters.length > 0 ? { filters } : {}),
    }))
}

/** A panel that runs one query and draws it as one of `vizTypes`. The tile's "Chart type" menu switches the kind. */
export function chartSpec(vizTypes: VizSpec[]): PanelSpec<ChartConfig, 'chart'> {
    const vizSchemas = vizTypes.map((viz) =>
        // Missing options are read as `{}`, so they are checked as `{}` too.
        z.strictObject({
            type: z.literal(viz.type),
            options: z.preprocess((options) => options ?? {}, viz.optionsSchema),
        })
    )
    return {
        type: 'chart',
        size: UNKNOWN_PANEL_SIZE,
        sizeFor: (panel) => vizTypes.find((viz) => viz.type === panel.config?.viz?.type)?.size ?? UNKNOWN_PANEL_SIZE,
        configSchema: z
            .strictObject({
                query: panelQuerySchema.optional(),
                targets: z.array(chartTargetSchema).min(1).max(MAX_CHART_TARGETS).optional(),
                project: z.int().positive().optional(),
                // Documents saved before the rename still say `stat`.
                viz: z.preprocess(
                    (viz) =>
                        viz && typeof viz === 'object' && (viz as { type?: unknown }).type === 'stat'
                            ? { ...viz, type: 'metric' }
                            : viz,
                    vizSchemas.length > 0 ? z.union(vizSchemas) : z.never()
                ),
                timeOverride: timeRangeSchema.optional(),
                time: timeRangeSchema.optional(),
                ignoredFilterTypes: z.array(z.string().min(1)).optional(),
                click: z.string().min(1).max(100).optional(),
                clickProperty: z.string().min(1).max(400).optional(),
                filterOverrides: z
                    .strictObject({
                        replace: z.boolean().optional(),
                        // Each kind checks its own config and value. Here a saved board is only kept from
                        // handing query code a config it cannot read, or a list that floods every target's request.
                        values: z
                            .array(
                                z.strictObject({
                                    type: z.string().min(1),
                                    config: z.record(z.string(), z.unknown()),
                                    value: z.unknown(),
                                })
                            )
                            .max(MAX_FILTER_OVERRIDES),
                    })
                    .optional(),
            })
            .refine((config) => (config.query === undefined) !== (config.targets === undefined), {
                message: 'A chart needs either a query or a list of targets, not both',
                path: ['query'],
            })
            .refine(
                (config) =>
                    new Set(config.targets?.map((target) => target.refId)).size === (config.targets?.length ?? 0),
                { message: "Each of a chart's targets needs its own refId", path: ['targets'] }
            ),
        allowedCustomizations: ['backgroundColor'],
        savedFilters: (config) =>
            (config.filterOverrides?.values ?? []).map((filter, index) => ({
                path: `filterOverrides.values[${index}]`,
                ...filter,
            })),
        refreshable: () => true,
    }
}

/** Every built-in kind of chart, without components, so code outside the browser can validate a document. */
export const BUILT_IN_VIZ_SPECS = [
    metricSpec,
    bigNumberSpec,
    lineSpec,
    barSpec,
    areaSpec,
    comboSpec,
    pieSpec,
    barListSpec,
    tableSpec,
    proportionSpec,
    funnelSpec,
    gaugeSpec,
    heatmapSpec,
    scatterSpec,
    boxPlotSpec,
    slopeSpec,
    sankeySpec,
    flameGraphSpec,
    retentionSpec,
] as VizSpec[]
