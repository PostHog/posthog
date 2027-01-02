import { z } from 'zod'

import { PostHogValidationError } from '@/lib/errors'
import { type TraceDetail, compactTraceResponse } from '@/lib/trace-compaction'
import { redactTraceResults } from '@/lib/trace-redaction'
import { casingAliasMap } from '@/tools/casing-aliases'
import { normalizeParamAliases, registerKeyPreservingPreprocess } from '@/tools/cast-helpers'
import {
    POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY,
    POSTHOG_META_KEY,
    type Context,
    type ToolBase,
    type ZodObjectAny,
} from '@/tools/types'

// LLM trace query kinds return every event with its full properties (entire
// prompts, completions, tool payloads, and whatever else the calling application
// attached). Their results are redacted down to the AI payload, then bounded, so
// a response carries neither a credential nor enough volume to blow the caller's
// context window.
const TRACE_QUERY_KINDS = new Set(['TraceQuery', 'TracesQuery'])

const TRACE_EVENTS_LIMIT = 1_000

const TRACE_DETAIL_FIELD = 'detail'
const DEFAULT_TRACE_DETAIL: TraceDetail = 'full'
const TRACE_DETAIL_DESCRIPTION =
    'How much of each event to return. "full" (default) returns the retained event properties, subject to response size limits. Set "summary" to browse trace and event metadata (IDs, timestamps, model, latency, tokens, cost, tools called, errors); prompts, outputs, and other content are left out and only their names are listed.'

/**
 * Add the `detail` control to the trace wrappers only. The field is a tool-level
 * control rather than part of the query body, and the backend trace queries
 * forbid unknown fields, so the handler strips it before POSTing.
 */
function withTraceDetail<T extends ZodObjectAny>(schema: T, kind: string): T {
    if (!TRACE_QUERY_KINDS.has(kind) || !(schema instanceof z.ZodObject)) {
        return schema
    }
    return schema.extend({
        [TRACE_DETAIL_FIELD]: z
            .enum(['summary', 'full'])
            .default(DEFAULT_TRACE_DETAIL)
            .optional()
            .describe(TRACE_DETAIL_DESCRIPTION),
    }) as unknown as T
}

const RECORDINGS_QUERY_KIND = 'RecordingsQuery'
const SPACED_ORDER = /^(\S+)\s+(asc|desc)$/

/** Agents send recording sorts as `desc`, `-start_time` or `start_time desc`, which the strict enums reject. */
export function normalizeRecordingsOrder(input: unknown): unknown {
    if (input === null || typeof input !== 'object' || Array.isArray(input)) {
        return input
    }
    const result = { ...(input as Record<string, unknown>) }
    if (typeof result.order_direction === 'string') {
        result.order_direction = result.order_direction.trim().toUpperCase()
    }
    if (typeof result.order === 'string') {
        let order = result.order.trim().toLowerCase()
        let direction: string | undefined
        const [, spacedOrder, spacedDirection] = SPACED_ORDER.exec(order) ?? []
        if (spacedOrder && spacedDirection) {
            order = spacedOrder
            direction = spacedDirection.toUpperCase()
        } else if (order.startsWith('-')) {
            order = order.slice(1)
            direction = 'DESC'
        }
        result.order = order
        if (direction && result.order_direction === undefined) {
            result.order_direction = direction
        }
    }
    return result
}
registerKeyPreservingPreprocess(normalizeRecordingsOrder)

interface QueryWrapperConfig<T extends ZodObjectAny> {
    name: string
    schema: T
    kind: string
    uiResourceUri?: string
    /**
     * Output format for the tool response. `'optimized'` surfaces the backend formatter output
     * (`formatted_results`) as the text content when available; `'json'` skips the formatter
     * override entirely and returns raw JSON. Omit to fall back to the default TOON encoding.
     */
    outputFormat?: 'optimized' | 'json'
    /**
     * When set, `_posthogUrl` uses `{baseUrl}{urlPrefix}` instead of `/insights/new#q=...`.
     * May contain `{param}` placeholders filled from the query body, e.g.
     * `/ai-observability/traces/{traceId}`.
     */
    urlPrefix?: string
}

const TEST_ACCOUNT_FILTER_FIELD = 'filterTestAccounts'

// A rolling hour window such as `-48h` has no complete day to keep, so clipping would shrink it.
const HOUR_RANGE = /^-?\d+h/i
const COMPLETE_PERIOD_COMPARE_KINDS = new Set(['WebOverviewQuery', 'WebStatsTableQuery'])

/**
 * An open-ended `-7d` holds a partial day, so a comparison sets ~7.5 days against a different
 * weekday mix and overstates the change several times over. Clip to complete days unless the
 * caller chose a `date_to`.
 */
export function applyCompletePeriodCompare(kind: string, query: Record<string, unknown>): void {
    if (!COMPLETE_PERIOD_COMPARE_KINDS.has(kind)) {
        return
    }
    const compareFilter = query.compareFilter as { compare?: boolean } | undefined
    if (!compareFilter?.compare) {
        return
    }
    const dateRange = (query.dateRange ?? {}) as Record<string, unknown>
    if (dateRange.date_to !== undefined && dateRange.date_to !== null) {
        return
    }
    if (dateRange.excludeIncompletePeriods !== undefined) {
        return
    }
    if (typeof dateRange.date_from === 'string' && HOUR_RANGE.test(dateRange.date_from)) {
        return
    }
    query.dateRange = { ...dateRange, excludeIncompletePeriods: true }
}

function hasTestAccountFilterField(schema: ZodObjectAny): schema is z.ZodObject<z.ZodRawShape> {
    return schema instanceof z.ZodObject && TEST_ACCOUNT_FILTER_FIELD in schema.shape
}

/**
 * Most generated query schemas hard-default `filterTestAccounts` to `false`, which
 * silently ignores the project's "Filter out internal and test users" default
 * (`test_account_filters_default_checked`) that the UI applies to every new
 * insight. Stripping the schema default lets an omitted value survive validation
 * as `undefined`, so the handler can fill in the project default instead. An
 * explicit `filterTestAccounts` from the caller always wins.
 *
 * Only a `false` default is stripped: a schema that defaults the field to `true`
 * (e.g. AssistantTracesQuery) is an intentional stricter product default, and
 * replacing it would flip its queries to unfiltered on projects where the
 * setting is unchecked.
 */
function withoutTestAccountFilterDefault<T extends ZodObjectAny>(schema: T): T {
    if (!hasTestAccountFilterField(schema)) {
        return schema
    }
    // `ZodRawShape` values are typed as core `$ZodType`, which hides `safeParse`.
    const field = schema.shape[TEST_ACCOUNT_FILTER_FIELD] as z.ZodType
    const omittedValue = field.safeParse(undefined)
    if (!omittedValue.success || omittedValue.data !== false) {
        return schema
    }
    return schema.extend({
        // Strict boolean, not `z.coerce.boolean()`: coercion turns the string
        // `"false"` into `true`, which would silently flip query semantics.
        [TEST_ACCOUNT_FILTER_FIELD]: z
            .boolean()
            .optional()
            .describe(
                'Exclude internal and test users by applying the respective filters. When omitted, follows the project\'s "Filter out internal and test users" default setting.'
            ),
    }) as unknown as T
}

/** Fills an omitted `filterTestAccounts` from the project's default, the way the UI does for a new insight. */
export async function applyProjectTestAccountDefault(context: Context, query: Record<string, unknown>): Promise<void> {
    if (query[TEST_ACCOUNT_FILTER_FIELD] !== undefined) {
        return
    }
    const project = await context.stateManager.getCachedOrFetchProject().catch(() => undefined)
    // Only inject `true`: when the project default is unchecked the field
    // stays omitted and the backend's own `false` default applies.
    if (project?.test_account_filters_default_checked) {
        query[TEST_ACCOUNT_FILTER_FIELD] = true
    }
}

/**
 * Kea Router decodes paths before route matching, and scenes decode captured parameters again.
 * Double encoding keeps opaque values within the route matcher character set through both steps.
 */
function encodeRouterPathSegment(value: string): string {
    const encodedValue = encodeURIComponent(value).replace(
        /[!'()*]/g,
        (character) => `%${character.charCodeAt(0).toString(16).toUpperCase()}`
    )
    return encodeURIComponent(encodedValue).replace(
        /[!'()*]/g,
        (character) => `%${character.charCodeAt(0).toString(16).toUpperCase()}`
    )
}

/**
 * Fill `{param}` placeholders in a `urlPrefix` from the query body. A placeholder the query
 * leaves unset (or sets to something other than a non-empty string/number) truncates the path
 * at that segment, so the link falls back to the closest parent page instead of pointing at a
 * literal `{traceId}`.
 */
function resolveUrlPrefix(urlPrefix: string, query: Record<string, unknown>): string {
    if (!urlPrefix.includes('{')) {
        return urlPrefix
    }
    const segments: string[] = []
    for (const segment of urlPrefix.split('/')) {
        if (!segment.includes('{')) {
            segments.push(segment)
            continue
        }
        const paramName = /^\{(\w+)\}$/.exec(segment)?.[1]
        const value = paramName === undefined ? undefined : query[paramName]
        if ((typeof value !== 'string' && typeof value !== 'number') || value === '') {
            break
        }
        segments.push(encodeRouterPathSegment(String(value)))
    }
    return segments.join('/')
}

function buildInsightUrl(
    kind: 'InsightVizNode' | 'DataTableNode',
    query: Record<string, unknown>,
    baseUrl: string,
    urlPrefix?: string
): string {
    if (urlPrefix) {
        return `${baseUrl}${resolveUrlPrefix(urlPrefix, query)}`
    }
    const q = encodeURIComponent(JSON.stringify({ kind, source: query }))
    return `${baseUrl}/insights/new#q=${q}`
}

export function createQueryWrapper<T extends ZodObjectAny>(config: QueryWrapperConfig<T>): () => ToolBase<T> {
    // Both the advertised tool schema and the handler's re-parse must use the
    // stripped schema — parsing with the original would re-apply the `false`
    // default and make omission indistinguishable from an explicit `false`.
    const schema = withTraceDetail(withoutTestAccountFilterDefault(config.schema), config.kind)
    const isTraceQuery = TRACE_QUERY_KINDS.has(config.kind)
    const toolSchema =
        config.kind === RECORDINGS_QUERY_KIND
            ? (z.preprocess(normalizeRecordingsOrder, schema) as unknown as T)
            : schema
    return () => ({
        name: config.name,
        schema: toolSchema,
        handler: async (context: Context, rawParams: z.infer<T>) => {
            const projectId = await context.stateManager.getProjectId()
            const params = toolSchema.parse(rawParams)
            // `output_format` is a tool-level control, not part of the query body. Strip it before
            // POSTing so it doesn't leak into the backend `kind: ...Query` payload.
            const { output_format: callerOutputFormat, ...queryParams } = params as typeof params & {
                output_format?: 'optimized' | 'json'
            }
            // `detail` is a trace-wrapper control, not part of the query body either.
            // Only the trace wrappers advertise it, so anywhere else a field of that
            // name belongs to the backend query and stays in `queryParams`.
            const traceDetailParams = queryParams as { [TRACE_DETAIL_FIELD]?: TraceDetail }
            const traceDetail = traceDetailParams[TRACE_DETAIL_FIELD] ?? DEFAULT_TRACE_DETAIL
            if (isTraceQuery) {
                delete traceDetailParams[TRACE_DETAIL_FIELD]
            }
            const query: Record<string, unknown> = {
                ...queryParams,
                kind: config.kind,
                ...(config.kind === 'TraceQuery' ? { eventsLimit: TRACE_EVENTS_LIMIT } : {}),
            }
            if (hasTestAccountFilterField(schema)) {
                await applyProjectTestAccountDefault(context, query)
            }
            applyCompletePeriodCompare(config.kind, query)
            const baseUrl = context.api.getProjectBaseUrl(projectId)
            const effectiveOutputFormat = callerOutputFormat ?? config.outputFormat

            if (config.kind.endsWith('ActorsQuery')) {
                const sourceKind = (query.source as Record<string, unknown> | undefined)?.kind
                const queryClient = context.api.query({ projectId })
                let data
                switch (sourceKind) {
                    case 'LifecycleQuery':
                        data = await queryClient.lifecycleActors({ query })
                        break
                    case 'TrendsQuery':
                        data = await queryClient.trendsActors({ query })
                        break
                    case 'PathsQuery':
                        data = await queryClient.pathsActors({ query })
                        break
                    case 'RetentionQuery':
                        data = await queryClient.retentionActors({ query })
                        break
                    case 'StickinessQuery':
                        data = await queryClient.stickinessActors({ query })
                        break
                    case 'FunnelsQuery':
                        data = await queryClient.funnelActors({ query })
                        break
                    default:
                        throw new Error(`Unsupported source kind for actors query: ${sourceKind}`)
                }
                return {
                    ...data,
                    _posthogUrl: buildInsightUrl('DataTableNode', data.query, baseUrl, config.urlPrefix),
                }
            }

            const runQuery = (): ReturnType<ReturnType<Context['api']['query']>['runQuery']> =>
                context.api.query({ projectId }).runQuery({ query })
            const data = await runQuery().catch((error: unknown) => {
                // A PostHog server that predates `eventsLimit`, such as an older self-hosted instance,
                // rejects the field, so read the trace uncapped there.
                if (
                    !('eventsLimit' in query) ||
                    !(error instanceof PostHogValidationError) ||
                    // A server that knows `eventsLimit` accepts TRACE_EVENTS_LIMIT, so only a server that
                    // predates the field gets here. That server also predates any machine-readable field a
                    // newer backend could add for this error, so the text is the only signal it sends.
                    // nosemgrep: mcp-reads-api-error-fields-not-text
                    !error.detail.includes('eventsLimit')
                ) {
                    throw error
                }
                delete query.eventsLimit
                return runQuery()
            })
            // The backend renders `formatted_results` from the unredacted results, and
            // some clients read that string in preference to the structured payload, so
            // a trace response never carries it.
            const shouldSurfaceFormatted = !isTraceQuery && effectiveOutputFormat !== 'json' && data.formatted_results
            // Include `query` in the payload so UI apps (TrendsVisualizer, LifecycleVisualizer)
            // can honor query-level filters like `lifecycleFilter.toggledLifecycles` and
            // `trendsFilter.display`.
            const response = {
                _posthogUrl: buildInsightUrl('InsightVizNode', query, baseUrl, config.urlPrefix),
                query,
                results: isTraceQuery ? redactTraceResults(data.results) : data.results,
                // Table queries (e.g. WebStatsTableQuery) return positional rows, so the
                // column names are the only way to read each cell.
                ...(Array.isArray(data.columns) && Array.isArray(data.results) ? { columns: data.columns } : {}),
                ...(data.warnings ? { warnings: data.warnings } : {}),
                ...(data.warehouse_suggestions?.length ? { warehouse_suggestions: data.warehouse_suggestions } : {}),
                ...(typeof data.disclaimer === 'string' ? { disclaimer: data.disclaimer } : {}),
                // Cursor-paginated queries (e.g. RecordingsQuery) need these for the caller to request the next page.
                ...(typeof data.has_next === 'boolean'
                    ? { has_next: data.has_next, next_cursor: data.next_cursor ?? null }
                    : {}),
                ...(config.kind === 'TraceQuery' && data.hasMore === true
                    ? {
                          _eventsLimit: {
                              limit: TRACE_EVENTS_LIMIT,
                              note: `The trace has more than ${TRACE_EVENTS_LIMIT} matching events, so only the earliest ${TRACE_EVENTS_LIMIT} were read and \`_truncated.totalEvents\` counts only those. totalCost, totalLatency, and the token totals cover every matching event. To read later events, run execute-sql on posthog.ai_events filtered by trace_id with LIMIT 1 BY uuid, or on events filtered by properties.$ai_trace_id when ai_events has no rows for the trace.`,
                          },
                      }
                    : {}),
            }
            if (isTraceQuery) {
                return compactTraceResponse(response, traceDetail, effectiveOutputFormat)
            }
            return {
                ...response,
                ...(shouldSurfaceFormatted ? { [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: data.formatted_results } : {}),
            }
        },
        _meta: {
            ...(config.uiResourceUri ? { ui: { resourceUri: config.uiResourceUri } } : {}),
            ...(config.outputFormat ? { [POSTHOG_META_KEY]: { outputFormat: config.outputFormat } } : {}),
        },
    })
}

const OUTPUT_FORMAT_FIELD = 'output_format'

interface CombinedQueryWrapperConfig {
    name: string
    combines: (() => ToolBase<ZodObjectAny>)[]
    uiResourceUri?: string
}

function literalKind(tool: ToolBase<ZodObjectAny>): string {
    let field: unknown = tool.schema instanceof z.ZodObject ? tool.schema.shape.kind : undefined
    if (field instanceof z.ZodDefault) {
        field = field.unwrap()
    }
    if (!(field instanceof z.ZodLiteral) || typeof field.value !== 'string') {
        throw new Error(`Query wrapper "${tool.name}" has no literal \`kind\` to combine on`)
    }
    return field.value
}

/**
 * One tool that hands each `query` to the wrapper that owns its `kind`. `output_format` stays at the
 * top level, where the tool result builder reads it.
 */
export function createCombinedQueryWrapper(config: CombinedQueryWrapperConfig): () => ToolBase<ZodObjectAny> {
    const toolsByKind = new Map<string, ToolBase<ZodObjectAny>>()
    const kindSchemas: z.ZodObject<z.ZodRawShape>[] = []
    const aliasMaps = new Map<string, Record<string, readonly string[]>>()
    const outputFormatByKind: Record<string, 'optimized' | 'json'> = {}
    for (const tool of config.combines.map((make) => make())) {
        const kind = literalKind(tool)
        toolsByKind.set(kind, tool)
        const schema = tool.schema as z.ZodObject<z.ZodRawShape>
        // A wrapper defaults its own `kind`; here `kind` picks the wrapper, so the caller must send it.
        const kindSchema = (
            OUTPUT_FORMAT_FIELD in schema.shape ? schema.omit({ [OUTPUT_FORMAT_FIELD]: true }) : schema
        ).extend({ kind: z.literal(kind) })
        kindSchemas.push(kindSchema)
        const aliasMap = casingAliasMap(kindSchema)
        if (aliasMap) {
            aliasMaps.set(kind, aliasMap)
        }
        const outputFormat = tool._meta?.[POSTHOG_META_KEY]?.outputFormat
        if (outputFormat) {
            outputFormatByKind[kind] = outputFormat
        }
    }
    // Direct calls accept either casing for each param (see `withCasingAliases`), which only reaches top-level params.
    const normalizeQueryCasing = (input: unknown): unknown => {
        const kind = (input as { kind?: unknown } | null)?.kind
        const aliasMap = typeof kind === 'string' ? aliasMaps.get(kind) : undefined
        return aliasMap ? normalizeParamAliases(aliasMap)(input) : input
    }
    const schema = z.object({
        query: z.preprocess(
            normalizeQueryCasing,
            z.discriminatedUnion('kind', kindSchemas as [z.ZodObject<z.ZodRawShape>, ...z.ZodObject<z.ZodRawShape>[]])
        ),
        [OUTPUT_FORMAT_FIELD]: z
            .enum(['optimized', 'json'])
            .optional()
            .describe(
                'Output format. "optimized" returns a human-readable summary when the query kind has one. "json" returns the raw query results as JSON.'
            ),
    })
    return () => ({
        name: config.name,
        schema,
        handler: async (context: Context, rawParams: unknown) => {
            const { query, output_format } = schema.parse(rawParams) as {
                query: Record<string, unknown> & { kind: string }
                output_format?: 'optimized' | 'json'
            }
            const tool = toolsByKind.get(query.kind)!
            return tool.handler(context, { ...query, ...(output_format ? { output_format } : {}) })
        },
        _meta: {
            ...(config.uiResourceUri ? { ui: { resourceUri: config.uiResourceUri } } : {}),
            ...(Object.keys(outputFormatByKind).length > 0 ? { [POSTHOG_META_KEY]: { outputFormatByKind } } : {}),
        },
    })
}
