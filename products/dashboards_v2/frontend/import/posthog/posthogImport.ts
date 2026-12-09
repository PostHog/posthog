import {
    type Dashboard,
    GRID,
    type GridTab,
    type SavedFilter,
    type Tile,
    columnWidthPx,
    spanPx,
} from '../../dashboard/document/dashboardTypes'
import { timeFilter } from '../../filters/time/timeFilterSpec'
import type { TimeRange } from '../../filters/time/timeRangeSchema'
import {
    VARIABLE_FILTER_TYPE,
    type VariableFilterConfig,
    refersTo,
    variableNameProblem,
} from '../../filters/variable/variableFilterSpec'
import type { ChartConfig } from '../../panels/chart/chartSpec'
import type { SavedPanel } from '../../panels/core/panelSchema'
import { markdownSpec } from '../../panels/markdown/markdownSpec'
import { MAX_QUERY_TEXT } from '../../query/querySchema'
import {
    type ImportResult,
    type ImportedVariable,
    type Json,
    type TileStatus,
    chartPanel,
    idMaker,
    importedTile,
    inline,
    notePanel,
    own,
    reportBuilder,
    isBoardTime,
    shownAs,
} from '../core/importReport'

// v1 lays tiles on 12 columns of 80px rows with 16px margins. Boards use `GRID.columns` columns of 22px steps.
const COLUMN_SCALE = GRID.columns / 12
const V1_ROW_PX = 80 + 16
const V2_ROW_PX = GRID.rowPx + GRID.gapPx
const DEFAULT_SIZE = { w: 6, h: 5 }

type V1Place = { x: number; y: number; w: number; h: number }

const VIZ_BY_KIND: Record<string, ChartConfig['viz']> = {
    FunnelsQuery: { type: 'funnel' },
    PathsQuery: { type: 'sankey' },
    LifecycleQuery: { type: 'bar', options: { stack: true } },
    DataTableNode: { type: 'table' },
}

const VIZ_BY_DISPLAY: Record<string, ChartConfig['viz']> = {
    ActionsLineGraph: { type: 'line' },
    ActionsLineGraphCumulative: { type: 'line' },
    ActionsAreaGraph: { type: 'area' },
    // v1 draws `ActionsBar` stacked too.
    ActionsBar: { type: 'bar', options: { stack: true } },
    ActionsStackedBar: { type: 'bar', options: { stack: true } },
    ActionsUnstackedBar: { type: 'bar' },
    ActionsBarValue: { type: 'bar', options: { orientation: 'horizontal' } },
    BoldNumber: { type: 'metric' },
    Metric: { type: 'metric' },
    ActionsTable: { type: 'table' },
    ActionsPie: { type: 'pie' },
    ActionsDonut: { type: 'donut' },
    ActionsProportionBar: { type: 'proportion' },
    TwoDimensionalHeatmap: { type: 'heatmap' },
    CalendarHeatmap: { type: 'calendar-heatmap' },
    BoxPlot: { type: 'box-plot' },
    SlopeGraph: { type: 'slope' },
    ScatterPlot: { type: 'scatter' },
    WorldMap: { type: 'world-map' },
}

// The query batch endpoint has no frames for a trends query drawn these ways, so the chart could only show an error.
const UNFRAMED_TRENDS_DISPLAYS: Record<string, string> = {
    TwoDimensionalHeatmap: 'heatmaps of trends',
    BoxPlot: 'box plots of trends',
    SlopeGraph: 'slope graphs of trends',
    ScatterPlot: 'scatter plots of trends',
}

// A funnel shown over time or as time to convert returns series or a histogram, not steps.
const VIZ_BY_FUNNEL_TYPE: Record<string, ChartConfig['viz']> = {
    trends: { type: 'line' },
    time_to_convert: { type: 'bar' },
}

const TEXT_APPEARANCE: SavedPanel['appearance'] = { backgroundColor: 'transparent', border: false }

// Kinds whose display picks the chart. Anything else falls back to a table.
const DISPLAY_KINDS = new Set(['TrendsQuery', 'StickinessQuery', 'HogQLQuery'])

// Web links and in-app paths only, so a converted link never runs script.
const SAFE_URL = /^(https?:\/\/|\/(?![/\\]))/i
// One quantifier per run of spaces, so a long run can't backtrack. The closing `#`s and spaces are trimmed after.
const LEADING_HEADING = /^\s*#{1,6}[ \t]+([^\n]*)(?:\n+|$)/
const V1_RELATIVE = /^-(\d+)([hdwmy])$/
// v1 writes months as `m`; boards read `m` as minutes and `M` as months.
const V2_UNIT: Record<string, string> = { h: 'h', d: 'd', w: 'w', m: 'M', y: 'y' }
const DATE_KEYS = new Set(['date_from', 'date_to', 'explicitDate'])

const FILTER_NAMES: Record<string, string> = {
    properties: 'property',
    breakdown_filter: 'breakdown',
    interval: 'interval',
    filterTestAccounts: 'test account',
    compareFilter: 'comparison',
    metricVariables: 'metrics variable',
}

function timePoint(v1: unknown): string | undefined {
    if (typeof v1 !== 'string' || !v1) {
        return undefined
    }
    const relative = V1_RELATIVE.exec(v1)
    const point = relative ? `now-${relative[1]}${V2_UNIT[relative[2]]}` : v1
    return isBoardTime(point) ? point : undefined
}

/** v1's date range as a board time range, or undefined when it has none or boards can't express it. */
function timeRange(dateFrom: unknown, dateTo: unknown): TimeRange | undefined {
    const from = timePoint(dateFrom)
    const to = dateTo ? timePoint(dateTo) : 'now'
    return from && to ? { from, to } : undefined
}

function hasValue(value: unknown): boolean {
    if (Array.isArray(value)) {
        return value.length > 0
    }
    if (value && typeof value === 'object') {
        return Object.keys(value).length > 0
    }
    return value !== undefined && value !== null && value !== ''
}

function v1Place(layouts: Json): V1Place | undefined {
    const sm = layouts?.sm
    if (sm && ['x', 'y', 'w', 'h'].every((key) => Number.isFinite(sm[key]))) {
        return { x: sm.x, y: sm.y, w: sm.w, h: sm.h }
    }
    return undefined
}

const toRows = (v1Rows: number): number => Math.round((v1Rows * V1_ROW_PX) / V2_ROW_PX)

function boardPlace(place: V1Place, top: number): Tile['place'] {
    const x = Math.min(GRID.columns - 1, Math.max(0, Math.round(place.x)) * COLUMN_SCALE)
    return {
        x,
        y: Math.max(0, toRows(place.y - top)),
        w: Math.min(GRID.columns - x, Math.max(1, Math.round(place.w)) * COLUMN_SCALE),
        // Both edges scale, so tiles that touched on v1 still touch here.
        h: Math.max(1, toRows(place.y - top + place.h) - toRows(place.y - top)),
    }
}

function insightSource(query: Json): Json {
    return query?.source && typeof query.source === 'object' ? query.source : query
}

function displayOf(query: Json): unknown {
    const source = insightSource(query)
    return query?.display ?? source?.trendsFilter?.display ?? source?.stickinessFilter?.display
}

function chartViz(query: Json): { viz: ChartConfig['viz']; lossy?: string } {
    const source = insightSource(query)
    if (source?.kind === 'FunnelsQuery') {
        const funnelType = source.funnelsFilter?.funnelVizType
        return {
            viz: (typeof funnelType === 'string' && own(VIZ_BY_FUNNEL_TYPE, funnelType)) || VIZ_BY_KIND.FunnelsQuery,
        }
    }
    // The table wrapper is checked first, as unwrapping it would draw a SQL table as a line.
    const byKind = own(VIZ_BY_KIND, String(query?.kind)) ?? own(VIZ_BY_KIND, String(source?.kind))
    if (byKind) {
        return { viz: byKind }
    }
    const display = displayOf(query)
    if (DISPLAY_KINDS.has(String(source?.kind)) || query?.kind === 'DataVisualizationNode') {
        const byDisplay = typeof display === 'string' ? own(VIZ_BY_DISPLAY, display) : undefined
        if (byDisplay) {
            return { viz: byDisplay }
        }
        return { viz: query?.kind === 'DataVisualizationNode' ? { type: 'table' } : { type: 'line' } }
    }
    return { viz: { type: 'table' }, lossy: shownAs(`chart for ${inline(source?.kind)}`, 'a table') }
}

// A text tile has no header, so a leading heading stays in the text, where it renders as a heading block.
function markdownPanel(text: string): SavedPanel {
    return { type: 'markdown', config: { text }, appearance: TEXT_APPEARANCE }
}

function headingTitle(body: string): string {
    const heading = LEADING_HEADING.exec(body)
    return heading ? heading[1].replace(/[\s#]+$/, '') : ''
}

// Estimates of what a text tile draws, from `MarkdownPanel.css` and the small card's padding. Update them when that
// CSS changes. A tile is sized for a board this wide.
const TEXT_BOARD_PX = 1280
const TEXT_PADDING_PX = 24
const TEXT_LINE_PX = 20
const TEXT_CHAR_PX = 7
const TEXT_BLOCK_GAP_PX = 7
const HEADING_SCALE: Record<number, number> = { 1: 1.5, 2: 1.25, 3: 1.1 }

function textRows(text: string, columns: number): number {
    const widthPx = spanPx(columns, columnWidthPx(TEXT_BOARD_PX, GRID.columns)) - TEXT_PADDING_PX
    let px = TEXT_PADDING_PX
    let blocks = 0
    for (const line of text.split('\n')) {
        if (!line.trim()) {
            continue
        }
        const level = /^\s*(#{1,6})[ \t]/.exec(line)?.[1].length ?? 0
        const scale = HEADING_SCALE[level] ?? 1
        const chars = Math.max(1, Math.floor(widthPx / (TEXT_CHAR_PX * scale)))
        px += Math.ceil(line.trim().length / chars) * TEXT_LINE_PX * scale
        blocks++
    }
    px += Math.max(0, blocks - 1) * TEXT_BLOCK_GAP_PX
    return Math.max(markdownSpec.size.minH ?? 1, Math.ceil((px + GRID.gapPx) / V2_ROW_PX))
}

/** A SQL variable's saved definition, as the `insight_variables` API returns it. */
export interface SqlVariableDefinition {
    id: string
    name: string
    code_name?: string | null
    type: 'String' | 'Number' | 'Boolean' | 'List' | 'Date'
    default_value?: unknown
    values?: unknown
    is_multi?: boolean
    values_query?: string | null
    values_query_connection_id?: string | null
}

/** A variable as a v1 dashboard or a tile's query saves it. `isNull` binds no value. */
type SavedVariable = { variableId?: unknown; code_name?: unknown; value?: unknown; isNull?: unknown }

/** `set` is the dashboard's own entry for the variable, and `saved` the entries of the tiles that name it. */
type UsedVariable = { id: string; name: string; set?: SavedVariable; saved: SavedVariable[] }

function savedVariables(variables: unknown): { id: string; name: string; variable: SavedVariable }[] {
    if (!variables || typeof variables !== 'object') {
        return []
    }
    return Object.entries<SavedVariable | null>(variables as Record<string, SavedVariable | null>)
        .map(([key, variable]) => ({
            id: String(variable?.variableId ?? key),
            name: String(variable?.code_name ?? ''),
            variable: variable ?? {},
        }))
        .filter(({ name }) => name)
}

/** The SQL variables the dashboard sets or a tile's query names, as v1 lists them above the dashboard. */
function usedVariables(root: Json): UsedVariable[] {
    const used = new Map<string, UsedVariable>()
    const entry = (id: string, name: string): UsedVariable => {
        const found = used.get(id) ?? { id, name, saved: [] }
        used.set(id, found)
        return found
    }
    for (const { id, name, variable } of savedVariables(root.variables)) {
        entry(id, name).set = variable
    }
    for (const tile of root.tiles) {
        const query = tile?.insight?.query
        const node = insightSource(query)
        // A tile kept as a note shows none of its values, so its saved picks stay out of the board's defaults.
        if (typeof node?.query !== 'string' || unsupportedQuery(query, displayOf(query))) {
            continue
        }
        for (const { id, name, variable } of savedVariables(node.variables)) {
            if (refersTo(node.query, name)) {
                entry(id, name).saved.push(variable)
            }
        }
    }
    return [...used.values()]
}

/** Saved values as the text a board filter holds, or undefined for none. A list option can be `{ value, label }`. */
function texts(raw: unknown): string[] | undefined {
    if (raw === undefined || raw === null) {
        return undefined
    }
    return (Array.isArray(raw) ? raw : [raw]).map((item: Json) =>
        String(item && typeof item === 'object' ? (item.value ?? item.label) : item)
    )
}

/** What a dashboard's or a tile's entry binds, or undefined when it leaves the variable to its default. */
function savedValues(entry: SavedVariable): string[] | undefined {
    return entry.isNull ? [] : texts(entry.value)
}

/** The value a variable starts with: the dashboard's, or else the one its tiles were saved with, or else its default. */
function startingValues({ set, saved }: UsedVariable, definition: SqlVariableDefinition | undefined): string[] {
    // An empty default means none, where an empty text a dashboard or a tile saved is a value.
    const defaults = (texts(definition?.default_value) ?? []).filter(Boolean)
    if (set && ('value' in set || set.isNull)) {
        return savedValues(set) ?? defaults
    }
    const perTile = saved.map((entry) => savedValues(entry) ?? defaults)
    // Tiles saved with different values each keep their own until a viewer picks one, as they do on the v1 dashboard.
    const tilesDisagree = new Set(perTile.map((values) => JSON.stringify(values))).size > 1
    if (tilesDisagree) {
        return []
    }
    return perTile[0] ?? defaults
}

function variableSource(
    definition: SqlVariableDefinition | undefined,
    values: string[]
): Partial<VariableFilterConfig> {
    if (definition?.type === 'Boolean') {
        return { source: 'custom', options: ['true', 'false'], valueType: 'boolean' }
    }
    if (definition?.type === 'Number') {
        return { valueType: 'number' }
    }
    if (definition?.type !== 'List') {
        return {}
    }
    // The board runs an options query against PostHog, so one on a warehouse connection keeps its fixed list.
    if (definition.values_query && !definition.values_query_connection_id) {
        return { source: 'query', query: definition.values_query }
    }
    // A value saved before the list was edited stays an option, so a viewer can pick it again.
    const options = [...new Set([...(texts(definition.values) ?? []), ...values])].filter(Boolean)
    return options.length > 0 ? { source: 'custom', options } : {}
}

// TODO(2026-12-07): a converted SQL tile still declares its variables by ID, so it needs the project's stored SQL
// variables when it runs. Rewrite these tiles to name `{variables.x}` alone, so a board runs without them.
function variableFilters(
    root: Json,
    definitions: SqlVariableDefinition[],
    report: ReturnType<typeof reportBuilder>
): { filters: SavedFilter[]; imported: ImportedVariable[] } {
    const filters: SavedFilter[] = []
    const imported: ImportedVariable[] = []
    const byId = new Map(definitions.map((definition) => [definition.id, definition]))
    const byCodeName = new Map(definitions.map((definition) => [definition.code_name, definition]))
    for (const variable of usedVariables(root)) {
        const { id, name, set } = variable
        const definition = byId.get(id) ?? byCodeName.get(name)
        // An empty text can't be a number, so a Number variable saved empty starts with no value.
        const values = startingValues(variable, definition).filter((value) => value || definition?.type !== 'Number')
        if (set?.isNull) {
            report.note(
                `The SQL variable ${inline(name)} was set to no value, which a board filter can't hold, so each chart uses its own saved value.`
            )
        }
        const problem = variableNameProblem(name, filters)
        if (problem) {
            report.note(`The SQL variable ${inline(name)} couldn't become a filter, so queries use its saved value.`)
        } else {
            const multi = values.length > 1 || (definition?.type === 'List' && definition.is_multi)
            const config: VariableFilterConfig = {
                name,
                source: 'textbox',
                ...variableSource(definition, values),
                ...(multi ? { multi: true } : {}),
                ...(values.length > 0 ? { default: { values } } : {}),
            }
            filters.push({
                id: `variable-${name}`,
                type: VARIABLE_FILTER_TYPE,
                label: definition?.name || name,
                config,
            })
        }
        imported.push({
            name,
            kind: 'sql',
            ...(values.length > 0 ? { value: values.join(', ') } : {}),
            ...(problem ? {} : { filter: true }),
        })
    }
    return { filters, imported }
}

/** What boards can't run or draw about this query, or undefined when a chart can show it. */
function unsupportedQuery(query: Json, display: unknown): string | undefined {
    const source = insightSource(query)
    if (source?.kind === 'TrendsQuery' && typeof display === 'string' && own(UNFRAMED_TRENDS_DISPLAYS, display)) {
        return UNFRAMED_TRENDS_DISPLAYS[display]
    }
    const breakdowns = source?.breakdownFilter?.breakdowns
    if (
        display === 'WorldMap' &&
        Array.isArray(breakdowns) &&
        breakdowns.length >= 2 &&
        breakdowns.some((b: Json) => String(b?.property).startsWith('$geoip_subdivision_1_'))
    ) {
        return 'region maps'
    }
    // The query batch endpoint runs queries on ClickHouse only, and refuses a target longer than `MAX_QUERY_TEXT`.
    if (
        [query, source].some(
            (node) => node?.connectionId || ![undefined, null, 'default'].includes(node?.executionTarget)
        )
    ) {
        return 'queries on a direct warehouse connection'
    }
    if (JSON.stringify({ query }).length > MAX_QUERY_TEXT) {
        return 'queries this long'
    }
    return undefined
}

interface ConvertedTile {
    panel: Tile['panel']
    title: string
    from: string
    status: TileStatus
    reasons: string[]
    /** The Markdown of a text tile, which sizes it. */
    text?: string
}

/** The query JSON schema's `definitions`, as `~/queries/schema.json` has them. */
export type QuerySchemaDefinitions = Record<string, Json>

function resolveRef(node: Json, definitions: QuerySchemaDefinitions): Json {
    let resolved = node
    // A ref chain is short; the cap only guards against a cycle.
    for (let hops = 0; hops < 10 && typeof resolved?.$ref === 'string'; hops++) {
        resolved = definitions[resolved.$ref.replace('#/definitions/', '')]
    }
    return resolved
}

// A branch can itself be a union, such as `AnyPropertyFilter` beside a nested group in a property group's items.
function flattenUnion(union: Json[], definitions: QuerySchemaDefinitions): Json[] {
    return union.flatMap((branch: Json) => {
        const resolved = resolveRef(branch, definitions)
        const nested = resolved?.anyOf ?? resolved?.oneOf
        return Array.isArray(nested) ? flattenUnion(nested, definitions) : [resolved]
    })
}

/** The one schema branch that describes this value, or undefined when it can't be told apart. */
function schemaFor(value: Json, node: Json, definitions: QuerySchemaDefinitions): Json {
    const resolved = resolveRef(node, definitions)
    const union = resolved?.anyOf ?? resolved?.oneOf
    if (!Array.isArray(union)) {
        return resolved
    }
    const branches = flattenUnion(union, definitions).filter(
        (branch: Json) => branch?.type === 'object' && branch.properties
    )
    const byKind = branches.filter((branch: Json) => branch.properties.kind?.const === value?.kind)
    if (byKind.length === 1) {
        return byKind[0]
    }
    return branches.length === 1 ? branches[0] : undefined
}

/**
 * The query without fields the query schema forbids. v1 keeps whatever an insight saved, including fields later
 * removed from the schema, and the query endpoint rejects a query that carries one.
 */
function pruneQuery(
    value: Json,
    node: Json,
    definitions: QuerySchemaDefinitions,
    dropped: Set<string>,
    path = ''
): Json {
    if (Array.isArray(value)) {
        const items = resolveRef(node, definitions)?.items
        return items ? value.map((item) => pruneQuery(item, items, definitions, dropped, path)) : value
    }
    if (!value || typeof value !== 'object') {
        return value
    }
    const schema = schemaFor(value, node, definitions)
    if (!schema?.properties) {
        return value
    }
    const pruned: Json = {}
    for (const [key, child] of Object.entries(value)) {
        const property = schema.properties[key]
        const at = path ? `${path}.${key}` : key
        if (property) {
            pruned[key] = pruneQuery(child, property, definitions, dropped, at)
        } else if (schema.additionalProperties !== false) {
            pruned[key] = child
        } else {
            dropped.add(at)
        }
    }
    return pruned
}

function convertTile(
    tile: Json,
    report: ReturnType<typeof reportBuilder>,
    definitions: QuerySchemaDefinitions | undefined
): ConvertedTile {
    const reasons: string[] = []
    let status: TileStatus = 'mapped'
    let panel: Tile['panel']
    let title = ''
    let from = 'unknown'
    let text: string | undefined

    if (tile.insight) {
        const insight = tile.insight
        const dropped = new Set<string>()
        const query =
            definitions && insight.query?.kind
                ? pruneQuery(insight.query, { $ref: `#/definitions/${insight.query.kind}` }, definitions, dropped)
                : insight.query
        title = String(insight.name || insight.derived_name || 'Untitled insight')
        from = String(insightSource(query)?.kind ?? 'insight')
        const display = displayOf(query)
        let what: string | undefined
        if (!query || typeof query !== 'object' || !query.kind) {
            status = 'unsupported'
            reasons.push('This insight has no query to copy.')
            panel = notePanel(title, '**Not supported yet:** this insight has no query.', [])
        } else if ((what = unsupportedQuery(query, display))) {
            report.query(false)
            status = 'unsupported'
            reasons.push(`Boards don't have ${what} yet.`)
            panel = notePanel(title, `**Not supported yet:** ${what}`, [])
        } else {
            report.query(true)
            const { viz: chosen, lossy } = chartViz(query)
            // Read from the saved query, because the query schema no longer has the field and pruning drops it.
            const hideGrid =
                insightSource(insight.query)?.trendsFilter?.showGridLines === false &&
                ['line', 'bar', 'area'].includes(chosen.type)
            const viz = hideGrid ? { ...chosen, options: { ...(chosen as Json).options, showGrid: false } } : chosen
            const lost = [...dropped].filter((at) => !at.endsWith('trendsFilter.showGridLines'))
            if (lost.length > 0) {
                reasons.push(`Settings the query no longer supports were left out: ${lost.map(inline).join(', ')}.`)
            }
            if (lossy) {
                reasons.push(lossy)
            }
            if (hasValue(tile.filters_overrides)) {
                reasons.push("The tile's own filter overrides were left out.")
            }
            const description = insight.description ? String(insight.description) : undefined
            panel = chartPanel(title, description, [{ refId: 'A', query: { language: 'query', query } }], viz)
            if (tile.transparent_background) {
                panel = { ...panel, appearance: { backgroundColor: 'transparent' } }
            }
            status = reasons.length > 0 ? 'partial' : 'mapped'
        }
    } else if (tile.text) {
        from = 'text'
        text = String(tile.text.body ?? '').replace(/\r\n?/g, '\n')
        panel = markdownPanel(text)
        title = headingTitle(text)
        if (text.includes('![')) {
            status = 'partial'
            reasons.push("Images in text cards may not show on boards. Check the tile's text.")
        }
    } else if (tile.button_tile) {
        from = 'button'
        const url = String(tile.button_tile.url ?? '').replace(/\s/g, '')
        const label = String(tile.button_tile.text || url).replace(/\s+/g, ' ')
        title = label
        if (SAFE_URL.test(url)) {
            text = `[${label.replace(/([\\[\]<>])/g, '\\$1')}](<${url.replace(/>/g, '%3E').replace(/\\/g, '%5C')}>)`
            panel = markdownPanel(text)
        } else {
            status = 'unsupported'
            reasons.push("Its link isn't a web address or a PostHog path, so it isn't kept as a link.")
            panel = notePanel(label, `**Not supported yet:** a button linking to \`${inline(url)}\``, [])
        }
    } else {
        const widgetType = String(tile.widget?.widget_type ?? 'unknown')
        from = `widget:${widgetType}`
        title = String(tile.widget?.name || widgetType)
        status = 'unsupported'
        reasons.push("Boards don't have this widget yet.")
        panel = notePanel(title, `**Not supported yet:** the \`${inline(widgetType)}\` widget`, [])
    }

    return { panel, title, from, status, reasons, text }
}

/**
 * A PostHog dashboard, as the dashboards API returns it, as a board. Each insight becomes a chart running the insight's
 * query inline, so later edits to the insight don't reach the board. Text cards and buttons become markdown.
 */
export function importPostHog(
    input: unknown,
    sqlVariables: SqlVariableDefinition[],
    definitions?: QuerySchemaDefinitions
): ImportResult {
    const root = input as Json
    if (!root || typeof root !== 'object' || !Array.isArray(root.tiles)) {
        throw new Error("This isn't a PostHog dashboard.")
    }
    const report = reportBuilder('posthog')
    const nextId = idMaker('ph')
    const tabId = idMaker('tab')
    const filters = root.filters && typeof root.filters === 'object' ? root.filters : {}
    const boardTime = timeRange(filters.date_from, filters.date_to)
    if (filters.date_from && !boardTime) {
        report.note(`The date range ${inline(filters.date_from)} has no board equivalent, so each chart keeps its own.`)
    }

    const liveTiles: Json[] = root.tiles.filter((tile: Json) => tile && !tile.deleted)
    // v1 stacks a tile with no saved layout below the others.
    let bottom = Math.max(0, ...liveTiles.map((tile) => v1Place(tile.layouts)).map((p) => (p ? p.y + p.h : 0)))

    interface Converted {
        place: V1Place
        id: string
        panel: Tile['panel']
        text?: string
    }
    const groups = new Map<string | null, Converted[]>()

    for (const tile of liveTiles) {
        let place = v1Place(tile.layouts)
        if (!place) {
            place = { x: 0, y: bottom, ...DEFAULT_SIZE }
            bottom += DEFAULT_SIZE.h
        }
        const { panel, title, from, status, reasons, text } = convertTile(tile, report, definitions)
        const id = nextId(title || from)
        report.tile({ tileId: id, title, from, status, reasons })
        const key = typeof tile.group_key === 'string' && tile.group_key ? tile.group_key : null
        groups.set(key, [...(groups.get(key) ?? []), { place, id, panel, text }])
    }

    const groupMeta: Json = root.customization?.groups ?? {}
    const groupTitle = (key: string, index: number): string => {
        const title = groupMeta?.[key]?.title
        return typeof title === 'string' && title ? title : `Group ${index}`
    }
    // v1 cards are often far taller than their text. A card is never made taller than on v1, where it scrolled.
    const tilesAt = (items: Converted[], top: number): Tile[] =>
        items.map((item) => {
            const place = boardPlace(item.place, top)
            if (item.text !== undefined) {
                place.h = Math.min(place.h, textRows(item.text, place.w))
            }
            return importedTile(item.id, place, item.panel)
        })
    const topOf = (items: Converted[]): number => Math.min(...items.map((item) => item.place.y))

    // v1 shows ungrouped tiles after every group.
    const ungrouped = groups.get(null)
    if (ungrouped) {
        groups.delete(null)
        groups.set(null, ungrouped)
    }
    const tabs: GridTab[] = []
    const grouped = [...groups.keys()].some((key) => key !== null)
    if (grouped && root.customization?.group_display === 'tabs') {
        ;[...groups.entries()].forEach(([key, items], index) => {
            const title = key === null ? 'Other tiles' : groupTitle(key, index + 1)
            tabs.push({ id: tabId(title), title, tiles: tilesAt(items, topOf(items)) })
        })
    } else {
        const tiles: Tile[] = []
        ;[...groups.entries()].forEach(([key, items], index) => {
            if (key === null) {
                tiles.push(...tilesAt(items, 0))
                return
            }
            const title = groupTitle(key, index + 1)
            const inner = tilesAt(items, topOf(items))
            const innerBottom = Math.max(0, ...inner.map((tile) => tile.place.y + tile.place.h))
            tiles.push({
                id: nextId(title),
                place: { x: 0, y: toRows(topOf(items)), w: GRID.columns, h: innerBottom + GRID.sectionChromeRows },
                panel: { type: 'section', title, tiles: inner },
            })
        })
        tabs.push({ id: tabId('Overview'), title: 'Overview', tiles })
    }

    const { filters: variables, imported } = variableFilters(root, sqlVariables, report)
    report.report.variables = imported
    const leftOut = Object.keys(filters)
        .filter((key) => !DATE_KEYS.has(key) && hasValue(filters[key]))
        .map((key) => own(FILTER_NAMES, key) ?? key)
    if (hasValue(root.quick_filter_ids)) {
        leftOut.push('quick')
    }
    if (leftOut.length > 0) {
        report.note(
            `The dashboard's ${leftOut.join(', ')} filters weren't carried over, so each chart runs with its own settings.`
        )
    }

    const tags = Array.isArray(root.tags) ? root.tags.filter((tag: unknown) => typeof tag === 'string') : []
    const dashboard: Dashboard = {
        version: 2,
        title: String(root.name || 'Untitled dashboard'),
        ...(root.description ? { description: String(root.description) } : {}),
        ...(tags.length > 0 ? { tags } : {}),
        showFilterBar: true,
        filters: [timeFilter(boardTime), ...variables],
        tabs,
    }
    return { dashboard, report: report.finish() }
}
