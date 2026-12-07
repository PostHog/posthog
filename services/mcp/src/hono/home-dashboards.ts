import { randomUUID } from 'node:crypto'

import type { Schemas } from '@/api/generated'
import { PostHogApiError } from '@/lib/errors'
import { isRecord } from '@/lib/plain-object'
import { analyzeQuery } from '@/tools/shared'
import type { Context } from '@/tools/types'
import type {
    HomeDashboard,
    HomeDashboardList,
    HomeDashboardRef,
    HomeDashboardSource,
    HomePartError,
    HomeTile,
    HomeTileLayout,
    HomeTileLoad,
    HomeTileMode,
    HomeTileResult,
} from '@/ui-apps/apps/home-data'

import {
    captureHomeError,
    homePartError,
    type HomeProject,
    isAccessDenied,
    projectApiPath,
    recover,
    sleep,
    startDeadline,
    textOrNull,
} from './home-data-api'

const LIST_SIZE = 20
const LIST_BUDGET_MS = 3 * 1000
const LOOKUP_BUDGET_MS = 2 * 1000
const DASHBOARD_BUDGET_MS = 6 * 1000
const TILE_BUDGET_MS = 25 * 1000
const POLL_BUDGET_MS = 10 * 1000
const MAX_TILES = 24
// Hosts limit how large a tool result can be, so a tile's results and the whole dashboard each have a size limit.
const TILE_RESULT_BYTES = 60_000
const DASHBOARD_RESULT_BYTES = 100_000
const RATE_LIMIT_RETRIES = 3
const RATE_LIMIT_FIRST_DELAY_MS = 1200
const RATE_LIMIT_BACKOFF = 1.2
const ERROR_MESSAGE_CHARS = 300

const HOMEPAGE_SETTINGS_PATH = '/api/user_home_settings/@me/'
const DASHBOARD_PATHNAME = /^\/project\/(\d+)\/dashboard\/(\d+)\/?$/

const RATE_LIMITED = 'rate_limited'
const WEB_TABLE_KINDS = new Set(['WebOverviewQuery', 'WebStatsTableQuery', 'WebVitalsPathBreakdownQuery'])
const WRAPPER_KINDS = new Set(['InsightVizNode', 'DataTableNode', 'DataVisualizationNode'])

const LIST_FAILED_MESSAGE = "PostHog couldn't load your dashboards."
const DASHBOARD_FAILED_MESSAGE = "PostHog couldn't load this dashboard."
const CANNOT_OPEN_DASHBOARD_MESSAGE =
    "PostHog can't open this dashboard. It doesn't exist, or you don't have access to it."
const TILE_FAILED_MESSAGE = "PostHog couldn't load this insight."
const NOT_FOUND_MESSAGE = "PostHog can't find this insight. It may have been deleted."
const NO_ACCESS_MESSAGE = "You don't have access to this insight."
const QUERY_FAILED_MESSAGE = "PostHog couldn't calculate this insight."
const TOO_LARGE_MESSAGE = 'This insight has too much data to show here.'
const BUSY_MESSAGE = 'PostHog is busy. Try again in a moment.'

const MISSING: HomeTileResult = { status: 'missing' }
const TEXT_RESULT: HomeTileResult = {
    status: 'ready',
    query: null,
    results: null,
    columns: null,
    last_refresh: null,
    stale: false,
    truncated: false,
}

const UTF8 = new TextEncoder()

type InsightRefresh = 'force_cache' | 'blocking' | 'force_blocking' | 'async' | 'force_async'
type ReadyResult = Extract<HomeTileResult, { status: 'ready' }>
type VisualizationPayload = Pick<ReadyResult, 'query' | 'results' | 'columns'>
type LimitedPayload = { payload: VisualizationPayload; truncated: boolean }
type QueryRun = { state: 'running' } | { state: 'done' } | { state: 'failed'; message: string }

interface QueryStatusPayload {
    id?: string
    complete?: boolean
    error?: boolean
    error_code?: string | null
    error_message?: string | null
}

interface InsightPayload {
    id?: number
    short_id?: string
    name?: string | null
    derived_name?: string | null
    description?: string | null
    query?: unknown
    result?: unknown
    columns?: unknown
    last_refresh?: string | null
    cache_target_age?: string | null
    query_status?: QueryStatusPayload | null
    user_access_level?: string | null
}

interface TilePayload {
    id: number
    insight?: InsightPayload | null
    text?: { body?: string | null } | null
    layouts?: unknown
}

interface DashboardPayload {
    id: number
    name?: string | null
    description?: string | null
    tiles?: TilePayload[] | null
}

interface DashboardCandidate {
    id: number
    source: HomeDashboardSource
}

interface DashboardRequest {
    project_id: number
    dashboard_id: number | null
}

interface TileRequest {
    project_id: number
    dashboard_id: number
    insight_id: number
    mode: HomeTileMode
    query_id: string | null
    refreshed_after: string | null
}

export async function loadDashboardList(
    context: Context,
    projectId: number
): Promise<HomeDashboardList | HomePartError> {
    const deadline = startDeadline(LIST_BUDGET_MS)
    try {
        const [pinned, recent] = await Promise.all([
            listDashboards(context, projectId, { pinned: true }, deadline.signal).catch(
                recover(context, 'dashboards', null)
            ),
            listDashboards(context, projectId, { ordering: '-last_viewed_at' }, deadline.signal).catch(
                recover(context, 'dashboards', null)
            ),
        ])
        if (pinned === null && recent === null) {
            return homePartError('dashboards', LIST_FAILED_MESSAGE)
        }
        const dashboards = new Map<number, HomeDashboardRef>()
        for (const dashboard of [...(pinned ?? []), ...(recent ?? [])]) {
            if (dashboards.size === LIST_SIZE) {
                break
            }
            if (!dashboards.has(dashboard.id)) {
                dashboards.set(dashboard.id, {
                    id: dashboard.id,
                    name: dashboardName(dashboard.name),
                    pinned: dashboard.pinned,
                    last_viewed_at: dashboard.last_viewed_at,
                })
            }
        }
        return { part: 'dashboards', state: 'ready', dashboards: [...dashboards.values()] }
    } finally {
        deadline.clear()
    }
}

export async function loadDashboard(
    context: Context,
    { project_id, dashboard_id }: DashboardRequest,
    project: Promise<HomeProject | null>
): Promise<HomeDashboard | HomePartError> {
    const baseUrl = context.api.getProjectBaseUrl(String(project_id))
    if (dashboard_id !== null) {
        try {
            return dashboardPart(await readDashboard(context, project_id, dashboard_id), 'argument', baseUrl)
        } catch (error) {
            captureHomeError(context, 'dashboard', error)
            return homePartError(
                'dashboard',
                isAccessDenied(error) ? CANNOT_OPEN_DASHBOARD_MESSAGE : DASHBOARD_FAILED_MESSAGE
            )
        }
    }
    const { candidates, complete } = await dashboardCandidates(context, project_id, project)
    for (const { id, source } of candidates) {
        try {
            return dashboardPart(await readDashboard(context, project_id, id), source, baseUrl)
        } catch (error) {
            if (!isAccessDenied(error)) {
                captureHomeError(context, 'dashboard', error)
                return homePartError('dashboard', DASHBOARD_FAILED_MESSAGE)
            }
        }
    }
    // When a lookup failed, a dashboard may exist that the page cannot see, so it shows an error and not the empty state.
    return complete
        ? { part: 'dashboard', state: 'ready', dashboard: null, tiles: [], more_tiles: 0 }
        : homePartError('dashboard', DASHBOARD_FAILED_MESSAGE)
}

export async function loadTile(context: Context, request: TileRequest): Promise<HomeTileLoad> {
    const result = request.mode === 'poll' ? await pollTile(context, request) : await computeTile(context, request)
    return {
        part: 'tile',
        state: 'ready',
        dashboard_id: request.dashboard_id,
        insight_id: request.insight_id,
        result,
    }
}

async function listDashboards(
    context: Context,
    projectId: number,
    filter: { pinned: true } | { ordering: '-last_viewed_at' },
    signal: AbortSignal
): Promise<Schemas.DashboardBasic[]> {
    const page = await context.api.request<Schemas.PaginatedDashboardBasicList>({
        method: 'GET',
        path: projectApiPath(projectId, 'dashboards/'),
        query: { ...filter, exclude_generated: true, limit: LIST_SIZE },
        timeoutMs: LIST_BUDGET_MS,
        signal,
    })
    return Array.isArray(page.results) ? page.results : []
}

async function dashboardCandidates(
    context: Context,
    projectId: number,
    project: Promise<HomeProject | null>
): Promise<{ candidates: DashboardCandidate[]; complete: boolean }> {
    const deadline = startDeadline(LOOKUP_BUDGET_MS)
    try {
        const [settings, fields, pinned, recent] = await Promise.all([
            homeSettingsDashboards(context, projectId, deadline.signal).catch(recover(context, 'dashboard', undefined)),
            project,
            listDashboards(context, projectId, { pinned: true }, deadline.signal).catch(
                recover(context, 'dashboard', null)
            ),
            listDashboards(context, projectId, { ordering: '-last_viewed_at' }, deadline.signal).catch(
                recover(context, 'dashboard', null)
            ),
        ])
        // PostHog's own home opens the user's homepage, then the user's own Today dashboard or the project's primary
        // dashboard, so the page opens the same one.
        const ordered: [number | null | undefined, HomeDashboardSource][] = [
            [settings?.homepage, 'homepage'],
            [settings?.today, 'primary'],
            [fields?.primary_dashboard, 'primary'],
            // `HomeDashboardSource` has no value for the product analytics Home tab, which shows the project's main dashboard.
            [fields?.home_tab_dashboard, 'primary'],
            [pinned?.[0]?.id, 'pinned'],
            [recent ? lastViewedDashboardId(recent) : null, 'recent'],
        ]
        const candidates: DashboardCandidate[] = []
        for (const [id, source] of ordered) {
            if (typeof id === 'number' && !candidates.some((candidate) => candidate.id === id)) {
                candidates.push({ id, source })
            }
        }
        return {
            candidates,
            complete: settings !== undefined && fields !== null && pinned !== null && recent !== null,
        }
    } finally {
        deadline.clear()
    }
}

interface HomeSettingsDashboards {
    homepage: number | null
    today: number | null
}

const NO_SETTINGS_DASHBOARDS: HomeSettingsDashboards = { homepage: null, today: null }

// The settings belong to the user's current project. A Today dashboard from another project fails to open, and the
// page falls through to the next candidate.
async function homeSettingsDashboards(
    context: Context,
    projectId: number,
    signal: AbortSignal
): Promise<HomeSettingsDashboards> {
    try {
        const settings = await context.api.request<Schemas.PinnedSceneTabs>({
            method: 'GET',
            path: HOMEPAGE_SETTINGS_PATH,
            timeoutMs: LOOKUP_BUDGET_MS,
            signal,
        })
        const match = DASHBOARD_PATHNAME.exec(settings.homepage?.pathname ?? '')
        return {
            homepage: match && Number(match[1]) === projectId ? Number(match[2]) : null,
            today: settings.primary_dashboard_is_personal ? (settings.primary_dashboard ?? null) : null,
        }
    } catch (error) {
        // A token limited to other projects cannot read the settings.
        if (isAccessDenied(error)) {
            return NO_SETTINGS_DASHBOARDS
        }
        throw error
    }
}

// The list sorts a dashboard the user never viewed by its creation time, so the first row may not be a viewed one.
function lastViewedDashboardId(dashboards: Schemas.DashboardBasic[]): number | null {
    let latest: { id: number; viewedAt: number } | null = null
    for (const { id, last_viewed_at } of dashboards) {
        const viewedAt = last_viewed_at ? Date.parse(last_viewed_at) : Number.NaN
        if (!Number.isNaN(viewedAt) && (latest === null || viewedAt > latest.viewedAt)) {
            latest = { id, viewedAt }
        }
    }
    return latest?.id ?? null
}

async function readDashboard(context: Context, projectId: number, dashboardId: number): Promise<DashboardPayload> {
    const deadline = startDeadline(DASHBOARD_BUDGET_MS)
    try {
        return await context.api.request<DashboardPayload>({
            method: 'GET',
            path: projectApiPath(projectId, `dashboards/${dashboardId}/`),
            // `force_cache` returns each tile's cached result and never starts a query, so the page draws at once and
            // loads the other tiles one by one.
            query: { refresh: 'force_cache' },
            timeoutMs: DASHBOARD_BUDGET_MS,
            signal: deadline.signal,
        })
    } finally {
        deadline.clear()
    }
}

function dashboardPart(dashboard: DashboardPayload, source: HomeDashboardSource, baseUrl: string): HomeDashboard {
    const now = Date.now()
    const renderable = inLayoutOrder(dashboard.tiles ?? []).filter((tile) => tile.insight || tile.text)
    const homeTiles = renderable.slice(0, MAX_TILES).map((tile) => toHomeTile(tile, baseUrl, now))
    // Every tile shows, text tiles included, so the tiles without their insight results come out of the dashboard limit
    // first. Insight results fill what is left in layout order, and the page loads the others one tile at a time.
    let remainingBytes =
        DASHBOARD_RESULT_BYTES - homeTiles.reduce((total, tile) => total + jsonBytes(withoutResults(tile)), 0)
    const tiles = homeTiles.map((tile) => {
        const resultBytes = jsonBytes(tile) - jsonBytes(withoutResults(tile))
        if (resultBytes > remainingBytes) {
            return withoutResults(tile)
        }
        remainingBytes -= resultBytes
        return tile
    })
    return {
        part: 'dashboard',
        state: 'ready',
        dashboard: {
            id: dashboard.id,
            name: dashboardName(dashboard.name),
            description: textOrNull(dashboard.description),
            url: `${baseUrl}/dashboard/${dashboard.id}`,
            source,
        },
        tiles,
        more_tiles: Math.max(0, renderable.length - MAX_TILES),
    }
}

function withoutResults(tile: HomeTile): HomeTile {
    return tile.kind === 'insight' && tile.result.status === 'ready' ? { ...tile, result: MISSING } : tile
}

function dashboardName(name: string | null | undefined): string {
    return name || 'Untitled dashboard'
}

function inLayoutOrder(tiles: TilePayload[]): TilePayload[] {
    const position = (tile: TilePayload): [number, number] => {
        const layout = smallLayout(tile)
        return layout ? [layout.y, layout.x] : [Number.MAX_SAFE_INTEGER, Number.MAX_SAFE_INTEGER]
    }
    return tiles
        .map((tile, index) => ({ tile, index, position: position(tile) }))
        .sort((a, b) => a.position[0] - b.position[0] || a.position[1] - b.position[1] || a.index - b.index)
        .map(({ tile }) => tile)
}

function smallLayout({ layouts }: TilePayload): HomeTileLayout | null {
    const layout = isRecord(layouts) ? layouts.sm : undefined
    if (!isRecord(layout)) {
        return null
    }
    const { x, y, w, h } = layout
    return typeof x === 'number' && typeof y === 'number' && typeof w === 'number' && typeof h === 'number'
        ? { x, y, w, h }
        : null
}

function toHomeTile(tile: TilePayload, baseUrl: string, now: number): HomeTile {
    const layout = smallLayout(tile)
    const { insight } = tile
    if (!insight) {
        return {
            id: tile.id,
            kind: 'text',
            insight_id: null,
            short_id: null,
            name: '',
            description: null,
            url: null,
            text: tile.text?.body ?? '',
            layout,
            result: TEXT_RESULT,
        }
    }
    const outcome = insightOutcome(insight, now)
    return {
        id: tile.id,
        kind: 'insight',
        insight_id: insight.id ?? null,
        short_id: insight.short_id ?? null,
        name: insight.name || insight.derived_name || 'Untitled insight',
        description: textOrNull(insight.description),
        url: insight.short_id ? `${baseUrl}/insights/${insight.short_id}` : null,
        text: null,
        layout,
        result: outcome === RATE_LIMITED ? MISSING : outcome,
    }
}

// A result the cache holds wins over a run in progress, so the page can draw the tile while the run finishes.
function insightOutcome(insight: InsightPayload, now: number): HomeTileResult | typeof RATE_LIMITED {
    if (insight.user_access_level === 'none') {
        return { status: 'error', message: NO_ACCESS_MESSAGE }
    }
    const status = insight.query_status
    if (status?.error) {
        return status.error_code === RATE_LIMITED
            ? RATE_LIMITED
            : { status: 'error', message: queryErrorMessage(status) }
    }
    if (insight.result !== null && insight.result !== undefined) {
        return readyResult(insight, now)
    }
    if (status?.complete === false) {
        return { status: 'computing', query_id: status.id || null }
    }
    return MISSING
}

// A status with an error code carries an exposed message, which PostHog writes for users. Other messages can hold
// internal details.
function queryErrorMessage({ error_code, error_message }: QueryStatusPayload): string {
    const message = error_code ? textOrNull(error_message) : null
    return message ? shortMessage(message) : QUERY_FAILED_MESSAGE
}

function shortMessage(message: string): string {
    return message.length > ERROR_MESSAGE_CHARS ? `${message.slice(0, ERROR_MESSAGE_CHARS - 1)}…` : message
}

function readyResult(insight: InsightPayload, now: number): HomeTileResult {
    const limited = withinLimit(visualizationPayload(insight.query, insight.result, insight.columns))
    if (!limited) {
        return { status: 'error', message: TOO_LARGE_MESSAGE }
    }
    const targetAge = insight.cache_target_age ? Date.parse(insight.cache_target_age) : Number.NaN
    return {
        status: 'ready',
        ...limited.payload,
        last_refresh: insight.last_refresh ?? null,
        stale: !Number.isNaN(targetAge) && targetAge < now,
        truncated: limited.truncated,
    }
}

// `QueryVisualization` draws a chart from the insight's inner query and its raw results. It formats web analytics
// tables from their raw rows and columns, and it draws every other table from `{ columns, results }`.
function visualizationPayload(query: unknown, results: unknown, columns: unknown): VisualizationPayload {
    const columnNames = Array.isArray(columns) && columns.every((column) => typeof column === 'string') ? columns : null
    const { visualization, innerQuery } = analyzeQuery(query)
    if (visualization !== 'table') {
        return { query: innerQuery ?? null, results, columns: columnNames }
    }
    const source = isRecord(query) && WRAPPER_KINDS.has(String(query.kind)) ? query.source : query
    if (isRecord(source) && WEB_TABLE_KINDS.has(String(source.kind))) {
        return { query: source, results, columns: columnNames }
    }
    return {
        query: isRecord(query) ? query : null,
        results: { columns: columnNames ?? [], results: Array.isArray(results) ? results : [] },
        columns: columnNames,
    }
}

function withinLimit(payload: VisualizationPayload): LimitedPayload | null {
    if (jsonBytes(payload) <= TILE_RESULT_BYTES) {
        return { payload, truncated: false }
    }
    const { results } = payload
    if (isTableResult(results)) {
        const rows = longestPrefix(
            results.results,
            TILE_RESULT_BYTES - jsonBytes({ ...payload, results: { ...results, results: [] } })
        )
        return rows && { payload: { ...payload, results: { ...results, results: rows } }, truncated: true }
    }
    if (Array.isArray(results)) {
        const items = longestPrefix(results, TILE_RESULT_BYTES - jsonBytes({ ...payload, results: [] }))
        return items && { payload: { ...payload, results: items }, truncated: true }
    }
    return null
}

function longestPrefix(items: unknown[], bytes: number): unknown[] | null {
    let used = 0
    let count = 0
    for (const item of items) {
        used += jsonBytes(item) + 1
        if (used > bytes) {
            break
        }
        count += 1
    }
    return count > 0 ? items.slice(0, count) : null
}

async function computeTile(context: Context, request: TileRequest): Promise<HomeTileResult> {
    const deadline = startDeadline(TILE_BUDGET_MS)
    const refresh = request.mode === 'force' ? 'force_blocking' : 'blocking'
    try {
        for (let retry = 0; ; retry++) {
            const outcome = insightOutcome(await readInsight(context, request, refresh, deadline.signal), Date.now())
            if (outcome !== RATE_LIMITED) {
                return outcome
            }
            if (retry === RATE_LIMIT_RETRIES) {
                break
            }
            await sleep(RATE_LIMIT_FIRST_DELAY_MS * RATE_LIMIT_BACKOFF ** retry, deadline.signal)
        }
        return await queueTile(context, request, deadline.signal)
    } catch (error) {
        // The query keeps running after the page stops waiting for it, and its result fills the cache that a poll reads.
        if (deadline.expired()) {
            return { status: 'computing', query_id: null }
        }
        captureHomeError(context, 'tile', error)
        return failedTileResult(error)
    } finally {
        deadline.clear()
    }
}

// The concurrency limit refuses blocking queries. A queued query waits for a free slot, and the page polls for it.
async function queueTile(context: Context, request: TileRequest, signal: AbortSignal): Promise<HomeTileResult> {
    const insight = await readInsight(context, request, request.mode === 'force' ? 'force_async' : 'async', signal)
    const status = insight.query_status
    if (status && !status.error && status.complete === false) {
        return { status: 'computing', query_id: status.id || null }
    }
    const outcome = insightOutcome(insight, Date.now())
    return outcome === RATE_LIMITED ? { status: 'error', message: BUSY_MESSAGE } : outcome
}

async function pollTile(context: Context, request: TileRequest): Promise<HomeTileResult> {
    const deadline = startDeadline(POLL_BUDGET_MS)
    try {
        if (request.query_id) {
            const run = await readQueryRun(context, request.project_id, request.query_id, deadline.signal)
            if (run.state === 'running') {
                return { status: 'computing', query_id: request.query_id }
            }
            if (run.state === 'failed') {
                return { status: 'error', message: run.message }
            }
        }
        const outcome = insightOutcome(await readInsight(context, request, 'force_cache', deadline.signal), Date.now())
        // A blocking run that outlived the page's wait leaves no status, and its result reaches the cache when it ends.
        // Until then the cache can hold the result that the page already shows.
        return outcome === RATE_LIMITED ||
            outcome.status === 'missing' ||
            refreshedNoLaterThan(outcome, request.refreshed_after)
            ? { status: 'computing', query_id: null }
            : outcome
    } catch (error) {
        if (deadline.expired()) {
            return { status: 'computing', query_id: request.query_id }
        }
        captureHomeError(context, 'tile', error)
        return failedTileResult(error)
    } finally {
        deadline.clear()
    }
}

function refreshedNoLaterThan(result: HomeTileResult, refreshedAfter: string | null): boolean {
    if (result.status !== 'ready' || refreshedAfter === null) {
        return false
    }
    const refreshed = result.last_refresh ? Date.parse(result.last_refresh) : Number.NaN
    return !(refreshed > Date.parse(refreshedAfter))
}

// A run that ended with an error drops out of the cache's status, so only the query status endpoint can report it.
async function readQueryRun(
    context: Context,
    projectId: number,
    queryId: string,
    signal: AbortSignal
): Promise<QueryRun> {
    try {
        const { query_status: status } = await context.api.request<{ query_status?: QueryStatusPayload }>({
            method: 'GET',
            path: projectApiPath(projectId, `query/${encodeURIComponent(queryId)}/`),
            timeoutMs: POLL_BUDGET_MS,
            signal,
        })
        return status?.complete === false ? { state: 'running' } : { state: 'done' }
    } catch (error) {
        if (error instanceof PostHogApiError && (error.status === 400 || error.status === 500)) {
            return { state: 'failed', message: runErrorMessage(parseQueryStatus(error.body)) }
        }
        if (signal.aborted) {
            throw error
        }
        captureHomeError(context, 'tile', error)
        return { state: 'done' }
    }
}

// The status endpoint answers a failed run with a message for the user, or with safe text in place of an internal error.
function runErrorMessage(status: QueryStatusPayload | null): string {
    const message = textOrNull(status?.error_message)
    return message ? shortMessage(message) : QUERY_FAILED_MESSAGE
}

function parseQueryStatus(body: string): QueryStatusPayload | null {
    try {
        const parsed: unknown = JSON.parse(body)
        return isRecord(parsed) && isRecord(parsed.query_status) ? (parsed.query_status as QueryStatusPayload) : null
    } catch {
        return null
    }
}

function readInsight(
    context: Context,
    { project_id, dashboard_id, insight_id }: TileRequest,
    refresh: InsightRefresh,
    signal: AbortSignal
): Promise<InsightPayload> {
    return context.api.request<InsightPayload>({
        method: 'GET',
        path: projectApiPath(project_id, `insights/${insight_id}/`),
        query: { from_dashboard: dashboard_id, refresh, client_query_id: randomUUID() },
        timeoutMs: TILE_BUDGET_MS,
        signal,
    })
}

function failedTileResult(error: unknown): HomeTileResult {
    if (error instanceof PostHogApiError && error.status === 404) {
        return { status: 'error', message: NOT_FOUND_MESSAGE }
    }
    return { status: 'error', message: isAccessDenied(error) ? NO_ACCESS_MESSAGE : TILE_FAILED_MESSAGE }
}

function isTableResult(value: unknown): value is { columns: unknown[]; results: unknown[] } {
    return isRecord(value) && Array.isArray(value.columns) && Array.isArray(value.results)
}

function jsonBytes(value: unknown): number {
    return UTF8.encode(JSON.stringify(value) ?? '').length
}
