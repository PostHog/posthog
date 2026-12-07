import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { buildHomeDataToolEntry, HOME_DATA_SCHEMA, type HomeSectionArgs, runHomeData } from '@/hono/home-data'
import { HomeRevisions } from '@/hono/home-revision'
import { PostHogApiError } from '@/lib/errors'
import type { Context } from '@/tools/types'
import type { HomeBriefing, HomePartResult } from '@/ui-apps/apps/home-data'

const { captureException } = vi.hoisted(() => ({ captureException: vi.fn() }))
vi.mock('@/lib/posthog', () => ({ getPostHogClient: () => ({ captureException }) }))

interface ApiCall {
    method: string
    path: string
    query?: Record<string, unknown>
    body?: Record<string, unknown>
    signal?: AbortSignal
}

type Route = (call: ApiCall) => unknown

const PROJECT = '/api/projects/7/'
const BASE_URL = 'https://app.example.com/project/7'
const CANNOT_OPEN_PROJECT = "PostHog can't open this project. It doesn't exist, or you don't have access to it."

function apiError(status: number, body = '{}'): PostHogApiError {
    return new PostHogApiError({ status, statusText: 'Error', body, url: 'https://api.example.com/', method: 'GET' })
}

function fakeApi(routes: Record<string, Route>): {
    context: Context
    calls: () => ApiCall[]
} {
    const request = vi.fn(async (call: ApiCall) => {
        const route = routes[call.path] ?? (call.path === PROJECT ? () => ({ id: 7 }) : undefined)
        if (!route) {
            throw apiError(404)
        }
        return route(call)
    })
    const context = {
        api: {
            request,
            config: { baseUrl: 'https://app.example.com' },
            getProjectBaseUrl: (projectId: string) => `https://app.example.com/project/${projectId}`,
        },
        getDistinctId: async () => 'user-1',
        stateManager: { getApiKey: async () => ({ suppress_analytics: false }) },
    } as unknown as Context
    return { context, calls: () => request.mock.calls.map(([call]) => call) }
}

function load(args: HomeSectionArgs, routes: Record<string, Route>): Promise<HomePartResult> {
    return runHomeData(fakeApi(routes).context, args)
}

function hangsUntilAborted({ signal }: ApiCall): Promise<never> {
    return new Promise((_, reject) => signal?.addEventListener('abort', () => reject(signal.reason)))
}

const sqlNode = { kind: 'DataVisualizationNode', source: { kind: 'HogQLQuery', query: 'select 1' } }

function insightTile(id: number, [x, y]: [number, number], insight: Record<string, unknown> = {}): unknown {
    return {
        id,
        layouts: { sm: { x, y, w: 6, h: 5 } },
        insight: {
            id: 300 + id,
            short_id: `tile${id}`,
            name: `Chart ${id}`,
            query: sqlNode,
            result: [[id]],
            columns: ['value'],
            last_refresh: '2026-12-04T09:00:00Z',
            cache_target_age: '2999-01-01T00:00:00Z',
            ...insight,
        },
        text: null,
    }
}

function tableOf(rows: number, cellChars: number, cell = 'x'): Record<string, unknown> {
    return { result: Array.from({ length: rows }, () => [cell.repeat(cellChars)]), columns: ['value'] }
}

function utf8Bytes(value: unknown): number {
    return new TextEncoder().encode(JSON.stringify(value)).length
}

function dashboardWith(tiles: unknown[]): Record<string, Route> {
    return { '/api/projects/7/dashboards/41/': () => ({ id: 41, name: 'Growth', description: '', tiles }) }
}

const dashboardArgs: HomeSectionArgs = { part: 'dashboard', project_id: 7, dashboard_id: 41 }

describe('home data', () => {
    beforeEach(() => {
        captureException.mockClear()
    })

    afterEach(() => {
        vi.useRealTimers()
    })

    it('advertises every part, and a project_id that the home part can leave null', () => {
        expect(buildHomeDataToolEntry().inputSchema.properties).toMatchObject({
            part: { enum: ['home', 'briefing', 'events', 'dashboards', 'dashboard', 'tile', 'revision'] },
            project_id: { anyOf: expect.arrayContaining([{ type: 'null' }]) },
        })
    })

    const pollArgs = {
        part: 'tile',
        project_id: 7,
        dashboard_id: 41,
        insight_id: 301,
        mode: 'poll',
        query_id: null,
        refreshed_after: null,
    }

    it.each(['../insights', 'run/1'])('refuses %s as a query_id', (queryId) => {
        expect(HOME_DATA_SCHEMA.safeParse({ ...pollArgs, query_id: queryId }).success).toBe(false)
    })

    it.each([
        { days: 1, accepted: true },
        { days: 90, accepted: true },
        { days: 0, accepted: false },
        { days: 91, accepted: false },
        { days: 7.5, accepted: false },
    ])('accepts $days briefing days: $accepted', ({ days, accepted }) => {
        expect(HOME_DATA_SCHEMA.safeParse({ part: 'briefing', project_id: 7, days }).success).toBe(accepted)
    })

    it.each([
        { reads: 'the user cannot open', project: () => Promise.reject(apiError(403)), state: 'error' },
        { reads: 'does not exist', project: () => Promise.reject(apiError(404)), state: 'error' },
        { reads: 'failed for another reason', project: () => Promise.reject(apiError(500)), state: 'ready' },
    ])('answers a project that $reads with state $state', async ({ project, state }) => {
        const result = await load(
            { part: 'dashboards', project_id: 7 },
            { [PROJECT]: project, '/api/projects/7/dashboards/': () => ({ results: [] }) }
        )

        expect(result).toEqual(
            state === 'error'
                ? { part: 'dashboards', state: 'error', message: CANNOT_OPEN_PROJECT }
                : { part: 'dashboards', state: 'ready', dashboards: [] }
        )
    })

    describe('dashboard resolution', () => {
        const viewed = (id: number, at: string | null): Record<string, unknown> => ({
            id,
            name: `Dashboard ${id}`,
            pinned: false,
            last_viewed_at: at,
        })

        it.each([
            {
                name: 'the dashboard_id argument comes first',
                dashboardId: 44,
                homepage: '/project/7/dashboard/45',
                project: { primary_dashboard: 42 },
                expected: { dashboard: { id: 44, source: 'argument' } },
            },
            {
                name: 'the homepage dashboard comes before the project dashboards',
                homepage: '/project/7/dashboard/45',
                recent: [viewed(46, '2026-12-01T09:00:00Z')],
                project: { home_tab_dashboard: 42, primary_dashboard: 43 },
                expected: { dashboard: { id: 45, source: 'homepage' } },
            },
            {
                name: "the user's own Today dashboard comes before the project's primary dashboard",
                today: 45,
                project: { home_tab_dashboard: 42, primary_dashboard: 43 },
                expected: { dashboard: { id: 45, source: 'primary' } },
            },
            {
                name: 'a homepage in another project is skipped',
                homepage: '/project/8/dashboard/45',
                project: { primary_dashboard: 43 },
                expected: { dashboard: { id: 43, source: 'primary' } },
            },
            {
                name: 'the primary dashboard comes before the Home tab dashboard',
                project: { home_tab_dashboard: 42, primary_dashboard: 43 },
                expected: { dashboard: { id: 43, source: 'primary' } },
            },
            {
                name: 'the Home tab dashboard comes before a pinned one',
                project: { home_tab_dashboard: 42 },
                expected: { dashboard: { id: 42, source: 'primary' } },
            },
            {
                name: 'a pinned dashboard comes before the most recently viewed one',
                recent: [viewed(45, '2026-12-01T09:00:00Z')],
                expected: { dashboard: { id: 44, source: 'pinned' } },
            },
            {
                name: 'the most recently viewed dashboard comes last',
                pinned: [],
                recent: [viewed(40, null), viewed(45, '2026-12-01T09:00:00Z'), viewed(46, '2026-11-20T09:00:00Z')],
                expected: { dashboard: { id: 45, source: 'recent' } },
            },
            {
                name: 'a dashboard that no longer opens falls through to the next one',
                homepage: '/project/7/dashboard/47',
                project: { home_tab_dashboard: 42 },
                expected: { dashboard: { id: 42, source: 'primary' } },
            },
            {
                name: 'a project with no dashboard to show gets the empty state',
                pinned: [],
                expected: { state: 'ready', dashboard: null, tiles: [], more_tiles: 0 },
            },
            {
                name: 'a homepage setting the token cannot read still gets the empty state',
                homepageStatus: 403,
                pinned: [],
                expected: { state: 'ready', dashboard: null, tiles: [], more_tiles: 0 },
            },
            {
                name: 'failed lookups show an error, not the empty state',
                listsFail: true,
                expected: { state: 'error', message: "PostHog couldn't load this dashboard." },
            },
            {
                name: 'a failed homepage lookup shows an error, not the empty state',
                homepageStatus: 500,
                pinned: [],
                expected: { state: 'error', message: "PostHog couldn't load this dashboard." },
            },
            {
                name: 'a dashboard_id that does not open shows an error',
                dashboardId: 47,
                expected: {
                    state: 'error',
                    message: "PostHog can't open this dashboard. It doesn't exist, or you don't have access to it.",
                },
            },
        ])(
            '$name',
            async ({
                dashboardId = null,
                homepage = null,
                today,
                homepageStatus,
                recent = [],
                pinned = [viewed(44, null)],
                project = {},
                listsFail,
                expected,
            }) => {
                const routes: Record<string, Route> = {
                    [PROJECT]: () => ({ id: 7, ...project }),
                    '/api/user_home_settings/@me/': () => {
                        if (homepageStatus) {
                            throw apiError(homepageStatus)
                        }
                        return {
                            tabs: [],
                            homepage: homepage ? { pathname: homepage } : null,
                            primary_dashboard: today ?? null,
                            primary_dashboard_is_personal: today !== undefined,
                        }
                    },
                    '/api/projects/7/dashboards/': ({ query }) => {
                        if (listsFail) {
                            throw apiError(500)
                        }
                        return { results: query?.pinned ? pinned : recent }
                    },
                }
                for (const id of [42, 43, 44, 45, 46]) {
                    routes[`/api/projects/7/dashboards/${id}/`] = () => ({ id, name: `Dashboard ${id}`, tiles: [] })
                }

                const result = await load({ part: 'dashboard', project_id: 7, dashboard_id: dashboardId }, routes)

                expect(result).toMatchObject({ part: 'dashboard', ...expected })
            }
        )
    })

    describe('dashboard tiles', () => {
        it('shows the first 24 renderable tiles in layout order, by row and then by column', async () => {
            const tiles = Array.from({ length: 26 }, (_, index) =>
                insightTile(index + 1, [(index % 2) * 6, Math.floor(index / 2) * 5])
            ).reverse()
            const buttonTile = {
                id: 99,
                insight: null,
                text: null,
                button_tile: {},
                layouts: { sm: { x: 0, y: 0, w: 6, h: 5 } },
            }

            const result = await load(dashboardArgs, dashboardWith([buttonTile, ...tiles]))

            expect(result).toMatchObject({
                tiles: Array.from({ length: 24 }, (_, index) => ({ id: index + 1 })),
                more_tiles: 2,
            })
        })

        it('marks a cached result past its target age as stale', async () => {
            const result = await load(
                dashboardArgs,
                dashboardWith([
                    insightTile(1, [0, 0], { cache_target_age: '2000-01-01T00:00:00Z' }),
                    insightTile(2, [6, 0], { cache_target_age: '2999-01-01T00:00:00Z' }),
                ])
            )

            expect(result).toMatchObject({ tiles: [{ result: { stale: true } }, { result: { stale: false } }] })
        })

        it.each([
            {
                content: 'a table',
                insight: tableOf(80, 1000),
                kept: (results: unknown) => (results as { results: unknown[] }).results.length,
            },
            {
                content: 'a table of multibyte text',
                insight: tableOf(80, 400, '漢'),
                kept: (results: unknown) => (results as { results: unknown[] }).results.length,
            },
            {
                content: 'a chart',
                insight: {
                    query: { kind: 'InsightVizNode', source: { kind: 'TrendsQuery', series: [] } },
                    result: Array.from({ length: 80 }, (_, index) => ({
                        label: `Series ${index}`,
                        data: Array(200).fill(1000),
                    })),
                },
                kept: (results: unknown) => (results as unknown[]).length,
            },
        ])('trims $content to the tile limit in bytes, and marks it as part of the data', async ({ insight, kept }) => {
            const result = await load(dashboardArgs, dashboardWith([insightTile(1, [0, 0], insight)]))

            const [tile] = (result as { tiles: { result: Record<string, unknown> }[] }).tiles
            const { query, results, columns, ...rest } = tile!.result
            expect(rest).toMatchObject({ status: 'ready', truncated: true })
            expect(utf8Bytes({ query, results, columns })).toBeLessThanOrEqual(60_000)
            expect(kept(results)).toBeGreaterThan(40)
        })

        it('refuses a tile whose first row cannot fit', async () => {
            const result = await load(dashboardArgs, dashboardWith([insightTile(1, [0, 0], tableOf(1, 70_000))]))

            expect(result).toMatchObject({
                tiles: [{ result: { status: 'error', message: 'This insight has too much data to show here.' } }],
            })
        })

        it('counts text tiles against the dashboard limit, and leaves the insight results past it for the page to load', async () => {
            const notes = 'Signups and activation for the week. '.repeat(100)
            const result = await load(
                dashboardArgs,
                dashboardWith([
                    insightTile(1, [0, 0], tableOf(48, 1000)),
                    insightTile(2, [0, 5], tableOf(48, 1000)),
                    insightTile(3, [0, 10], tableOf(48, 1000)),
                    { id: 4, insight: null, text: { body: notes }, layouts: { sm: { x: 0, y: 15, w: 12, h: 2 } } },
                ])
            )

            expect(result).toMatchObject({
                tiles: [
                    { result: { status: 'ready', truncated: false } },
                    { result: { status: 'missing' } },
                    { result: { status: 'missing' } },
                    { kind: 'text', text: notes, result: { status: 'ready' } },
                ],
            })
            expect(utf8Bytes((result as { tiles: unknown[] }).tiles)).toBeLessThanOrEqual(100_000)
        })
    })

    describe('tile loads', () => {
        const tileArgs = (
            mode: 'fill' | 'poll' | 'force',
            queryId: string | null = null,
            refreshedAfter: string | null = null
        ): HomeSectionArgs => ({
            part: 'tile',
            project_id: 7,
            dashboard_id: 41,
            insight_id: 301,
            mode,
            query_id: queryId,
            refreshed_after: refreshedAfter,
        })
        const INSIGHT = '/api/projects/7/insights/301/'
        const refused = {
            result: null,
            query_status: {
                id: '',
                error: true,
                error_code: 'rate_limited',
                error_message: 'concurrency_limit_exceeded',
            },
        }
        const insightRefreshes = (calls: ApiCall[]): unknown[] =>
            calls.filter((call) => call.path === INSIGHT).map((call) => call.query?.refresh)

        const trendsSource = { kind: 'TrendsQuery', series: [{ kind: 'EventsNode', event: 'signed_up' }] }
        const trendsSeries = [{ label: 'signed_up', data: [3, 5], days: ['2026-12-02', '2026-12-03'], count: 8 }]
        const webStatsSource = { kind: 'WebStatsTableQuery', breakdownBy: 'Page' }
        const webColumns = ['context.columns.breakdown_value', 'context.columns.visitors']

        it.each([
            {
                name: 'a chart passes its inner query and raw series',
                insight: { query: { kind: 'InsightVizNode', source: trendsSource }, result: trendsSeries },
                expected: { query: trendsSource, results: trendsSeries, columns: null },
            },
            {
                name: 'a SQL table wraps its rows with their columns',
                insight: { query: sqlNode, result: [['/pricing', 12]], columns: ['path', 'views'] },
                expected: {
                    query: sqlNode,
                    results: { columns: ['path', 'views'], results: [['/pricing', 12]] },
                    columns: ['path', 'views'],
                },
            },
            {
                name: 'a web analytics table keeps its raw rows and columns',
                insight: {
                    query: { kind: 'DataTableNode', source: webStatsSource },
                    result: [['/pricing', [12, 10]]],
                    columns: webColumns,
                },
                expected: { query: webStatsSource, results: [['/pricing', [12, 10]]], columns: webColumns },
            },
        ])('$name', async ({ insight, expected }) => {
            const result = await load(tileArgs('fill'), { [INSIGHT]: () => ({ ...insight, last_refresh: null }) })

            expect(result).toEqual({
                part: 'tile',
                state: 'ready',
                dashboard_id: 41,
                insight_id: 301,
                result: { status: 'ready', ...expected, last_refresh: null, stale: false, truncated: false },
            })
        })

        it.each([
            { mode: 'fill' as const, refresh: 'blocking' },
            { mode: 'force' as const, refresh: 'force_blocking' },
        ])('a $mode load calculates with $refresh through the insight endpoint', async ({ mode, refresh }) => {
            const { context, calls } = fakeApi({ [INSIGHT]: () => ({ query: sqlNode, result: [], columns: [] }) })

            const result = await runHomeData(context, tileArgs(mode))

            expect(result).toMatchObject({ result: { status: 'ready' } })
            expect(calls().find((call) => call.path === INSIGHT)?.query).toMatchObject({ from_dashboard: 41, refresh })
        })

        it.each([
            { mode: 'fill' as const, blocking: 'blocking', queued: 'async' },
            { mode: 'force' as const, blocking: 'force_blocking', queued: 'force_async' },
        ])(
            'a $mode load that the concurrency limit refuses retries, then queues',
            async ({ mode, blocking, queued }) => {
                vi.useFakeTimers()
                const { context, calls } = fakeApi({
                    [INSIGHT]: ({ query }) =>
                        query?.refresh === queued
                            ? { result: null, query_status: { id: 'run-1', complete: false } }
                            : refused,
                })

                const pending = runHomeData(context, tileArgs(mode))
                await vi.advanceTimersByTimeAsync(1200 + 1440 + 1728)

                expect(await pending).toMatchObject({ result: { status: 'computing', query_id: 'run-1' } })
                expect(insightRefreshes(calls())).toEqual([blocking, blocking, blocking, blocking, queued])
            }
        )

        it.each([
            {
                name: 'failed with a message written for users',
                insight: {
                    result: null,
                    query_status: { error: true, error_code: 'invalid_query', error_message: 'Unknown column: plan.' },
                },
                message: 'Unknown column: plan.',
            },
            {
                name: 'failed with an internal error',
                insight: {
                    result: null,
                    query_status: {
                        error: true,
                        error_code: null,
                        error_message: 'Code: 241. DB::Exception: Memory limit exceeded on example-host-1',
                    },
                },
                message: "PostHog couldn't calculate this insight.",
            },
            {
                name: 'the user has no access to',
                insight: { user_access_level: 'none', query: sqlNode, result: [[1]], columns: ['value'] },
                message: "You don't have access to this insight.",
            },
        ])('a load of an insight that $name shows the right message', async ({ insight, message }) => {
            const result = await load(tileArgs('fill'), { [INSIGHT]: () => insight })

            expect(result).toMatchObject({ result: { status: 'error', message } })
        })

        it('stops waiting at the deadline and leaves the page to poll', async () => {
            vi.useFakeTimers()
            const { context } = fakeApi({ [INSIGHT]: hangsUntilAborted })

            const pending = runHomeData(context, tileArgs('fill'))
            await vi.advanceTimersByTimeAsync(25_000)

            expect(await pending).toMatchObject({ result: { status: 'computing', query_id: null } })
        })

        it.each([
            {
                name: 'a run in progress keeps computing without reading the insight',
                queryId: 'run-1',
                status: () => ({ query_status: { id: 'run-1', complete: false } }),
                insight: { result: null },
                expected: { status: 'computing', query_id: 'run-1' },
                refreshes: [],
            },
            {
                name: 'a run that failed reports its error',
                queryId: 'run-1',
                status: () =>
                    Promise.reject(
                        apiError(
                            400,
                            JSON.stringify({ query_status: { error: true, error_message: 'Unknown table.' } })
                        )
                    ),
                insight: { result: null },
                expected: { status: 'error', message: 'Unknown table.' },
                refreshes: [],
            },
            {
                name: 'a run that failed inside PostHog reports the text that PostHog gives in place of the error',
                queryId: 'run-1',
                status: () =>
                    Promise.reject(
                        apiError(
                            500,
                            JSON.stringify({
                                query_status: {
                                    error: true,
                                    error_message: 'Something went wrong running this query.',
                                },
                            })
                        )
                    ),
                insight: { result: null },
                expected: { status: 'error', message: 'Something went wrong running this query.' },
                refreshes: [],
            },
            {
                name: 'a finished run reads the cached result',
                queryId: 'run-1',
                status: () => ({ query_status: { id: 'run-1', complete: true } }),
                insight: { query: sqlNode, result: [[1]], columns: ['value'] },
                expected: { status: 'ready' },
                refreshes: ['force_cache'],
            },
            {
                name: 'an empty cache with no run keeps computing',
                queryId: null,
                status: () => ({}),
                insight: { result: null },
                expected: { status: 'computing', query_id: null },
                refreshes: ['force_cache'],
            },
            {
                name: 'the result that the tile already shows keeps computing while a refresh runs',
                queryId: null,
                refreshedAfter: '2026-12-04T09:00:00Z',
                status: () => ({}),
                insight: { query: sqlNode, result: [[1]], columns: ['value'], last_refresh: '2026-12-04T09:00:00Z' },
                expected: { status: 'computing', query_id: null },
                refreshes: ['force_cache'],
            },
            {
                name: 'a result newer than the one the tile shows is ready',
                queryId: null,
                refreshedAfter: '2026-12-04T09:00:00Z',
                status: () => ({}),
                insight: { query: sqlNode, result: [[2]], columns: ['value'], last_refresh: '2026-12-04T09:00:31Z' },
                expected: { status: 'ready', last_refresh: '2026-12-04T09:00:31Z' },
                refreshes: ['force_cache'],
            },
        ])('a poll: $name', async ({ queryId, refreshedAfter = null, status, insight, expected, refreshes }) => {
            const { context, calls } = fakeApi({ '/api/projects/7/query/run-1/': status, [INSIGHT]: () => insight })

            const result = await runHomeData(context, tileArgs('poll', queryId, refreshedAfter))

            expect(calls().some(({ path }) => path === PROJECT)).toBe(false)
            expect(result).toMatchObject({ result: expected })
            expect(insightRefreshes(calls())).toEqual(refreshes)
        })
    })

    describe('briefing', () => {
        const RECAP = '/api/projects/7/web_analytics/recap/'
        const QUERY = '/api/projects/7/query/'
        const filteringProject = (): unknown => ({ id: 7, test_account_filters_default_checked: true })
        const number = { format: 'number', higher_is_better: true } as const
        const recap = (dataStatus: string): Record<string, unknown> => ({
            visitors: { current: 1200, previous: 1000, change: null },
            pageviews: { current: 3000, previous: null, change: null },
            sessions: { current: 1500, previous: 1500, change: null },
            bounce_rate: { current: 50, previous: 40, change: null },
            avg_session_duration: { current: '2m 34s', previous: '2m', change: null },
            top_pages: [
                {
                    host: 'shop.example.com',
                    path: '/pricing',
                    visitors: 300,
                    change: { percent: 45, direction: 'Up' },
                },
                {
                    host: 'www.example.com',
                    path: '/pricing',
                    visitors: 40,
                    change: { percent: 10, direction: 'Up' },
                },
            ],
            top_sources: [{ name: 'news.example.com', visitors: 90, change: null }],
            highlights: [
                {
                    id: 'milestone',
                    emoji: 'party',
                    title: 'Milestone unlocked',
                    value: '1,000 visitors',
                    detail: 'You crossed a new visitor milestone this week.',
                },
                {
                    id: 'rising_page',
                    emoji: 'up',
                    title: 'Rising star page',
                    value: '/pricing',
                    detail: 'Up 45% in visitors week over week.',
                },
                { id: 'quiet_day', emoji: 'calm', title: 'Quiet day', value: 'Sunday', detail: '' },
            ],
            metadata: { data_status: dataStatus },
            period_label: 'Last 7 days',
        })
        const webSeries = {
            results: [{ data: [150, 160, 170, 180, 170, 190, 180] }, { data: [400, 410, 420, 430, 440, 450, 460] }],
        }

        it('maps the web recap, and a higher bounce rate is the worse direction', async () => {
            const { context, calls } = fakeApi({
                [PROJECT]: filteringProject,
                [RECAP]: () => recap('ok'),
                [QUERY]: () => webSeries,
            })

            const result = await runHomeData(context, { part: 'briefing', project_id: 7, days: 7 })

            expect(result).toEqual({
                part: 'briefing',
                state: 'ready',
                kind: 'web',
                days: 7,
                period_label: 'Last 7 days',
                metrics: [
                    {
                        key: 'visitors',
                        label: 'Visitors',
                        value: 1200,
                        previous: 1000,
                        change: 0.2,
                        ...number,
                        series: webSeries.results[0]!.data,
                    },
                    {
                        key: 'pageviews',
                        label: 'Page views',
                        value: 3000,
                        previous: null,
                        change: null,
                        ...number,
                        series: webSeries.results[1]!.data,
                    },
                    {
                        key: 'sessions',
                        label: 'Sessions',
                        value: 1500,
                        previous: 1500,
                        change: 0,
                        ...number,
                        series: [],
                    },
                    {
                        key: 'avg_session_duration',
                        label: 'Session duration',
                        value: 154,
                        previous: 120,
                        change: expect.closeTo(34 / 120, 10),
                        format: 'duration',
                        higher_is_better: true,
                        series: [],
                    },
                    {
                        key: 'bounce_rate',
                        label: 'Bounce rate',
                        value: 0.5,
                        previous: 0.4,
                        change: expect.closeTo(0.25, 10),
                        format: 'percent',
                        higher_is_better: false,
                        series: [],
                    },
                ],
                highlights: [
                    {
                        id: 'milestone',
                        kind: 'milestone',
                        title: 'Milestone unlocked',
                        value: '1,000 visitors',
                        detail: null,
                        url: `${BASE_URL}/web`,
                    },
                    {
                        id: 'rising_page',
                        kind: 'rising',
                        title: 'Rising star page',
                        value: '/pricing',
                        detail: 'Visitors up 45% from the previous period.',
                        url: `${BASE_URL}/web`,
                    },
                    {
                        id: 'quiet_day',
                        kind: 'other',
                        title: 'Quiet day',
                        value: 'Sunday',
                        detail: null,
                        url: `${BASE_URL}/web`,
                    },
                ],
                url: `${BASE_URL}/web`,
            })
            expect(calls().find(({ path }) => path === RECAP)?.query).toEqual({ days: 7, compare: true })
            expect(calls().find(({ path }) => path === QUERY)?.body).toMatchObject({
                query: { dateRange: { date_from: '-7d', excludeIncompletePeriods: true }, filterTestAccounts: true },
            })
        })

        const productQueries =
            (failing: string | null = null): Route =>
            ({ body }) => {
                const { kind, query } = (body as { query: { kind: string; query?: string } }).query
                if (kind !== 'HogQLQuery') {
                    return { results: [] }
                }
                if (failing && query?.includes(failing)) {
                    throw apiError(500)
                }
                if (query?.includes('days_ago')) {
                    return {
                        results: [
                            [1, 5, 50],
                            [3, 7, 70],
                        ],
                    }
                }
                if (query?.includes('startsWith')) {
                    return { results: [['signed_up', 12, 10]] }
                }
                return { results: [[40, 32, 900, 0, 0, 0]] }
            }
        const PRODUCT_BRIEFING: HomeBriefing = {
            part: 'briefing',
            state: 'ready',
            kind: 'product',
            days: 7,
            period_label: 'Last 7 days',
            metrics: [
                {
                    key: 'active_users',
                    label: 'Active users',
                    value: 40,
                    previous: 32,
                    change: 0.25,
                    ...number,
                    series: [0, 0, 0, 0, 7, 0, 5],
                },
                {
                    key: 'events',
                    label: 'Events',
                    value: 900,
                    previous: null,
                    change: null,
                    ...number,
                    series: [0, 0, 0, 0, 70, 0, 50],
                },
            ],
            highlights: [
                {
                    id: 'top_event_1',
                    kind: 'other',
                    title: 'Top event',
                    value: 'signed_up',
                    detail: '12 times, up 20% from the previous period.',
                    url: `${BASE_URL}/activity/events`,
                },
            ],
            url: `${BASE_URL}/activity/events`,
        }

        it.each([
            { reads: 'the recap finds no web sessions', recapRoute: () => recap('no_web_sessions') },
            { reads: 'the user has no web analytics access', recapRoute: () => Promise.reject(apiError(403)) },
            { reads: 'the recap fails for another reason', recapRoute: () => Promise.reject(apiError(500)) },
        ])('falls back to product metrics when $reads', async ({ recapRoute }) => {
            const { context, calls } = fakeApi({
                [PROJECT]: filteringProject,
                [RECAP]: recapRoute,
                [QUERY]: productQueries(),
            })

            const result = await runHomeData(context, { part: 'briefing', project_id: 7, days: 7 })

            expect(result).toEqual(PRODUCT_BRIEFING)
            const hogql = calls()
                .filter(({ path }) => path === QUERY)
                .map(({ body }) => (body as { query: { kind: string } }).query)
                .filter(({ kind }) => kind === 'HogQLQuery')
            expect(hogql).toEqual(
                Array(3).fill(
                    expect.objectContaining({
                        query: expect.stringContaining('{filters}'),
                        values: { days: 7, comparison_days: 14 },
                        filters: { filterTestAccounts: true },
                    })
                )
            )
        })

        it.each([
            {
                query: 'daily counts',
                failing: 'days_ago',
                expected: { metrics: PRODUCT_BRIEFING.metrics.map((metric) => ({ ...metric, series: [] })) },
            },
            { query: 'top events', failing: 'startsWith', expected: { highlights: [] } },
        ])('keeps the product totals when the $query query fails', async ({ failing, expected }) => {
            const result = await load(
                { part: 'briefing', project_id: 7, days: 7 },
                { [RECAP]: () => recap('no_web_sessions'), [QUERY]: productQueries(failing) }
            )

            expect(result).toEqual({ ...PRODUCT_BRIEFING, ...expected })
        })

        it.each([
            {
                kind: 'web',
                routes: { [RECAP]: () => ({ ...recap('ok'), period_label: 'Last 1 days' }), [QUERY]: () => webSeries },
            },
            { kind: 'product', routes: { [RECAP]: () => recap('no_web_sessions'), [QUERY]: productQueries() } },
        ])('names a one-day $kind briefing Yesterday', async ({ kind, routes }) => {
            const result = await load({ part: 'briefing', project_id: 7, days: 1 }, routes)

            expect(result).toMatchObject({ kind, days: 1, period_label: 'Yesterday' })
        })
    })

    describe('error tracking', () => {
        const eventsArgs: HomeSectionArgs = { part: 'events', project_id: 7, after: null }

        it('reports a section that failed because of a bug', async () => {
            const failure = apiError(500)
            const { context } = fakeApi({ '/api/projects/7/query/': () => Promise.reject(failure) })

            expect(await runHomeData(context, eventsArgs)).toMatchObject({ state: 'error' })

            await vi.waitFor(() => expect(captureException).toHaveBeenCalledTimes(1))
            expect(captureException).toHaveBeenCalledWith(failure, {
                distinctId: 'user-1',
                properties: expect.objectContaining({
                    home_part: 'events',
                    $exception_fingerprint: 'home-data:events',
                }),
            })
        })

        it.each([
            { failure: 'an access rule', route: () => Promise.reject(apiError(403)), waitMs: 0 },
            { failure: 'a rate limit', route: () => Promise.reject(apiError(429)), waitMs: 0 },
            { failure: 'a slow query', route: hangsUntilAborted, waitMs: 10_000 },
        ])('does not report a section that failed because of $failure', async ({ route, waitMs }) => {
            vi.useFakeTimers()
            const { context } = fakeApi({ '/api/projects/7/query/': route })

            const pending = runHomeData(context, eventsArgs)
            await vi.advanceTimersByTimeAsync(waitMs)

            expect(await pending).toMatchObject({ state: 'error' })
            await vi.runAllTimersAsync()
            expect(captureException).not.toHaveBeenCalled()
        })
    })

    describe('events', () => {
        const row = [
            'a6f1c2d4-0000-4000-8000-000000000001',
            'signed_up',
            '2026-12-04T10:15:30.123456Z',
            'visitor-1',
            'https://shop.example.com/cart',
            'Firefox',
            'Linux',
            'Lisbon',
            'PT',
        ]

        it.each([
            {
                name: 'a poll reads again from five minutes before the newest event the page holds, for late events',
                after: '2026-12-04T10:15:00.000001Z',
                windows: [[row]],
                values: [{ days: 1, after: '2026-12-04T10:10:00.000Z' }],
            },
            {
                name: 'a poll with nothing new does not look further back',
                after: '2026-12-04T10:15:00.000001Z',
                windows: [[]],
                values: [{ days: 1, after: '2026-12-04T10:10:00.000Z' }],
            },
            {
                name: 'a first load looks back 30 days when the last day had no events',
                after: null,
                windows: [[], [row]],
                values: [{ days: 1 }, { days: 30 }],
            },
        ])('$name', async ({ after, windows, values }) => {
            const answers = [...windows]
            const { context, calls } = fakeApi({ '/api/projects/7/query/': () => ({ results: answers.shift() ?? [] }) })

            const result = await runHomeData(context, { part: 'events', project_id: 7, after })

            expect(calls().some(({ path }) => path === PROJECT)).toBe(false)
            const queries = calls()
                .filter((call) => call.path === '/api/projects/7/query/')
                .map(({ body }) => body as { query: { query: string; values: unknown }; refresh: string })
            expect(queries.map(({ query }) => query.values)).toEqual(values)
            expect(queries.every(({ refresh }) => refresh === 'force_blocking')).toBe(true)
            expect(
                queries.every(
                    ({ query }) => query.query.includes('timestamp > toDateTime({after})') === (after !== null)
                )
            ).toBe(true)
            expect(result).toEqual({
                part: 'events',
                state: 'ready',
                events: windows.at(-1)!.length
                    ? [
                          {
                              uuid: row[0],
                              event: 'signed_up',
                              timestamp: row[2],
                              distinct_id: 'visitor-1',
                              url: 'https://shop.example.com/cart',
                              browser: 'Firefox',
                              os: 'Linux',
                              city: 'Lisbon',
                              country_code: 'PT',
                          },
                      ]
                    : [],
                url: `${BASE_URL}/activity/live`,
            })
        })
    })

    describe('revision', () => {
        function store(): ConstructorParameters<typeof HomeRevisions>[0] {
            const values = new Map<string, string>()
            return {
                get: vi.fn(async (key: string) => values.get(key) ?? null),
                set: vi.fn(async (key: string, value: string) => {
                    values.set(key, value)
                    return 'OK'
                }),
            }
        }

        it('answers the time of the last write by this user in this project, and 0 for anyone else', async () => {
            vi.useFakeTimers({ toFake: ['Date'], now: 1_765_000_000_000 })
            const { context } = fakeApi({})
            const revisions = new HomeRevisions(store())
            await revisions.bump({ ...context, stateManager: { getProjectId: async () => '7' } } as unknown as Context)
            const otherUser = { ...context, getDistinctId: async () => 'user-2' } as Context

            expect(await runHomeData(context, { part: 'revision', project_id: 7 }, revisions)).toEqual({
                part: 'revision',
                state: 'ready',
                rev: 1_765_000_000_000,
            })
            expect(await runHomeData(otherUser, { part: 'revision', project_id: 7 }, revisions)).toMatchObject({
                rev: 0,
            })
            expect(await runHomeData(context, { part: 'revision', project_id: 8 }, revisions)).toMatchObject({
                rev: 0,
            })
        })

        it('answers no revision when the store cannot be read, so the page skips that answer', async () => {
            vi.spyOn(console, 'warn').mockImplementation(() => {})
            const { context } = fakeApi({})
            const revisions = new HomeRevisions({ ...store(), get: vi.fn().mockRejectedValue(new Error('redis down')) })

            const result = await runHomeData(context, { part: 'revision', project_id: 7 }, revisions)

            expect(result).toEqual({ part: 'revision', state: 'ready', rev: null })
        })
    })
})
