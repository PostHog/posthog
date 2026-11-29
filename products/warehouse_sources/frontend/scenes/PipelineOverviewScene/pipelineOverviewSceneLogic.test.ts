import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { lemonToast } from '@posthog/lemon-ui'

import { ApiError } from 'lib/api-error'

import { initKeaTests } from '~/test/init'

import { pipelineOverviewSceneLogic } from './pipelineOverviewSceneLogic'

jest.mock('products/data_warehouse/frontend/generated/api', () => ({
    dataWarehouseJobStatsRetrieve: jest.fn(),
    dataWarehouseTotalRowsStatsRetrieve: jest.fn(),
    dataWarehouseDataHealthIssuesRetrieve: jest.fn(),
    dataWarehouseCompletedActivityRetrieve: jest.fn(),
    dataWarehouseRunningActivityRetrieve: jest.fn(),
}))

jest.mock('products/warehouse_sources/frontend/generated/api', () => ({
    externalDataDestinationsList: jest.fn(),
    externalDataSchemasPartialUpdate: jest.fn(),
    externalDataSourcesList: jest.fn(),
}))

jest.unmock('lib/utils/concurrencyController')

jest.mock('lib/components/AppMetrics/appMetricsLogic', () => ({
    loadAppMetricsTimeSeries: jest.fn(),
}))

const api = jest.requireMock('products/data_warehouse/frontend/generated/api')
const wsApi = jest.requireMock('products/warehouse_sources/frontend/generated/api')
const metrics = jest.requireMock('lib/components/AppMetrics/appMetricsLogic')

type Settle = { resolve: (value: unknown) => void; reject: (error: unknown) => void }

const response = (label: string): Record<string, unknown> => ({
    labels: [label],
    interval: 'day',
    timezone: 'UTC',
    series: [],
})

const issue = (overrides: Record<string, any> = {}): Record<string, any> => ({
    id: 'issue-1',
    name: 'charges',
    type: 'external_data_sync',
    status: 'failed',
    error: 'it broke',
    failed_at: '2026-09-25T10:00:00Z',
    url: '/data-management/sources/1',
    ...overrides,
})

describe('pipelineOverviewSceneLogic', () => {
    let logic: ReturnType<typeof pipelineOverviewSceneLogic.build>

    beforeEach(() => {
        initKeaTests()
        api.dataWarehouseJobStatsRetrieve.mockResolvedValue({ days: 7, total_jobs: 0 })
        api.dataWarehouseTotalRowsStatsRetrieve.mockResolvedValue({ total_rows: 0 })
        api.dataWarehouseDataHealthIssuesRetrieve.mockResolvedValue({ results: [], count: 0 })
        api.dataWarehouseCompletedActivityRetrieve.mockResolvedValue({ results: [], next: null, previous: null })
        api.dataWarehouseRunningActivityRetrieve.mockResolvedValue({ results: [], next: null, previous: null })
        wsApi.externalDataDestinationsList.mockResolvedValue({ results: [] })
        wsApi.externalDataSourcesList.mockResolvedValue({ results: [] })
        metrics.loadAppMetricsTimeSeries.mockResolvedValue({ labels: [], interval: 'day', timezone: 'UTC', series: [] })
        logic = pipelineOverviewSceneLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        jest.clearAllMocks()
    })

    it('has answered nothing while its loaders are still in flight', () => {
        // `null` rather than an empty list, so the scene can tell "not asked yet" from "nothing
        // is wrong" and never renders the healthy state over a pending load.
        logic.unmount()
        // A promise the test never settles, so the in-flight state can be asserted rather than raced.
        api.dataWarehouseDataHealthIssuesRetrieve.mockReturnValue(new Promise(() => {}))
        api.dataWarehouseJobStatsRetrieve.mockReturnValue(new Promise(() => {}))

        logic.mount()

        expect(logic.values.healthIssues).toBeNull()
        expect(logic.values.jobStats).toBeNull()
        expect(logic.values.loadingFirstTime).toBe(true)
    })

    it('orders issues worst first', async () => {
        // The point of the section is that the worst pipeline is the one you see, whatever order
        // the endpoint happened to return.
        api.dataWarehouseDataHealthIssuesRetrieve.mockResolvedValue({
            count: 4,
            results: [
                issue({ id: 'a', status: 'disabled' }),
                issue({ id: 'b', status: 'degraded' }),
                issue({ id: 'c', status: 'failed' }),
                issue({ id: 'd', status: 'billing_limit' }),
            ],
        })

        await expectLogic(logic, () => logic.actions.loadHealthIssues()).toFinishAllListeners()

        expect(logic.values.issuesBySeverity.map((i: any) => i.status)).toEqual([
            'failed',
            'billing_limit',
            'degraded',
            'disabled',
        ])
    })

    it('counts only syncs as failing syncs', async () => {
        // The tile says "of them syncs", so a failed materialized view must not inflate it.
        api.dataWarehouseDataHealthIssuesRetrieve.mockResolvedValue({
            count: 2,
            results: [issue({ id: 'a' }), issue({ id: 'b', type: 'materialized_view' })],
        })

        await expectLogic(logic, () => logic.actions.loadHealthIssues()).toFinishAllListeners()

        expect(logic.values.failingSyncCount).toEqual(1)
    })

    it('keeps only import issues in the health list', async () => {
        // The endpoint answers for the whole warehouse. Its `destination` type is a batch export
        // or a CDP destination, not a warehouse destination, so showing it here would label
        // another product's failure as one of this scene's pipelines.
        api.dataWarehouseDataHealthIssuesRetrieve.mockResolvedValue({
            count: 5,
            results: [
                issue({ id: 'a', type: 'materialized_view' }),
                issue({ id: 'b', type: 'external_data_sync' }),
                issue({ id: 'c', type: 'destination' }),
                issue({ id: 'd', type: 'source' }),
                issue({ id: 'e', type: 'transformation' }),
            ],
        })

        await expectLogic(logic, () => logic.actions.loadHealthIssues()).toFinishAllListeners()

        expect(logic.values.issuesBySeverity.map((i: any) => i.id).sort()).toEqual(['b', 'd'])
    })

    it('leaves materialized view runs out of the failures list', async () => {
        api.dataWarehouseCompletedActivityRetrieve.mockResolvedValue({
            next: null,
            previous: null,
            results: [
                { id: 'r1', type: 'Materialized view', name: 'account_activity', status: 'Failed' },
                { id: 'r2', type: 'Stripe', name: 'charges', status: 'Failed' },
            ],
        })

        await expectLogic(logic, () => logic.actions.loadRecentRuns()).toFinishAllListeners()

        expect(logic.values.recentRunRows.map((r: any) => r.id)).toEqual(['r2'])
    })

    it('asks for every finished run, plus the ones in flight', async () => {
        // The section lists all runs now, not only failures, and a sync that started seconds ago
        // has not finished — so it only appears if the running endpoint is asked too.
        api.dataWarehouseCompletedActivityRetrieve.mockResolvedValue({
            results: [{ id: 'done', type: 'Stripe', name: 'charges', status: 'Completed' }],
            next: null,
            previous: null,
        })
        api.dataWarehouseRunningActivityRetrieve.mockResolvedValue({
            results: [{ id: 'live', type: 'Stripe', name: 'invoices', status: 'Running' }],
            next: null,
            previous: null,
        })

        await expectLogic(logic, () => logic.actions.loadRecentRuns()).toFinishAllListeners()

        expect(api.dataWarehouseCompletedActivityRetrieve).toHaveBeenCalledWith(
            expect.anything(),
            expect.objectContaining({ outcome: 'all' })
        )
        expect(api.dataWarehouseRunningActivityRetrieve).toHaveBeenCalledWith(
            expect.anything(),
            expect.objectContaining({ kind: 'import', cutoff_days: 7, limit: 50 })
        )
        // Running first, so what is happening now is at the top of the table.
        expect(logic.values.recentRunRows.map((r: any) => r.id)).toEqual(['live', 'done'])
    })

    it('prefers a finished run when it also appears in the running response', async () => {
        const run = { id: 'same', type: 'Stripe', name: 'charges' }
        api.dataWarehouseCompletedActivityRetrieve.mockResolvedValue({
            results: [{ ...run, status: 'Completed' }],
            next: null,
            previous: null,
        })
        api.dataWarehouseRunningActivityRetrieve.mockResolvedValue({
            results: [{ ...run, status: 'Running' }],
            next: null,
            previous: null,
        })

        await expectLogic(logic, () => logic.actions.loadRecentRuns()).toFinishAllListeners()

        expect(logic.values.recentRunRows).toEqual([expect.objectContaining({ id: 'same', status: 'Completed' })])
    })

    it('leaves the billing-period row total alone when the window changes', async () => {
        // Rows are per billing period and health is current state, so refetching them on a window
        // change would be three wasted requests per click.
        api.dataWarehouseJobStatsRetrieve.mockClear()
        api.dataWarehouseTotalRowsStatsRetrieve.mockClear()

        await expectLogic(logic, () => logic.actions.setWindow(30)).toFinishAllListeners()

        expect(logic.values.window).toEqual(30)
        expect(api.dataWarehouseJobStatsRetrieve).toHaveBeenCalledWith(
            expect.anything(),
            expect.objectContaining({ days: 30 })
        )
        expect(api.dataWarehouseTotalRowsStatsRetrieve).not.toHaveBeenCalled()
    })

    it('refresh reloads everything', async () => {
        api.dataWarehouseJobStatsRetrieve.mockClear()
        api.dataWarehouseTotalRowsStatsRetrieve.mockClear()
        api.dataWarehouseDataHealthIssuesRetrieve.mockClear()
        api.dataWarehouseCompletedActivityRetrieve.mockClear()

        await expectLogic(logic, () => logic.actions.refresh()).toFinishAllListeners()

        expect(api.dataWarehouseJobStatsRetrieve).toHaveBeenCalled()
        expect(api.dataWarehouseTotalRowsStatsRetrieve).toHaveBeenCalled()
        expect(api.dataWarehouseDataHealthIssuesRetrieve).toHaveBeenCalled()
        expect(api.dataWarehouseCompletedActivityRetrieve).toHaveBeenCalled()
    })

    it('asks for each destination by id rather than one breakdown over every instance', async () => {
        // The breakdown is capped at 100 rows. A team with thousands of tables pushes every
        // destination out of that cap, which emptied the chart on a real project.
        logic.unmount()
        wsApi.externalDataDestinationsList.mockResolvedValue({
            results: [
                { id: 'dest-1', name: 'PostHog warehouse', type: 'PostHogWarehouse' },
                { id: 'dest-2', name: 'Analytics Postgres', type: 'Postgres' },
            ],
        })
        wsApi.externalDataSourcesList.mockResolvedValue({
            results: [{ id: 'source-1', schemas: [{ id: 'schema-1' }, { id: 'schema-2' }] }],
        })
        metrics.loadAppMetricsTimeSeries.mockResolvedValue({
            labels: ['2026-09-27', '2026-09-28'],
            interval: 'day',
            timezone: 'UTC',
            series: [{ name: 'rows_synced', values: [10, 20] }],
        })

        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        const asked = metrics.loadAppMetricsTimeSeries.mock.calls.map(([request]: any[]) => request)
        // One request per destination, plus one request restricted to schema attribution keys.
        expect(asked.map((r: any) => r.instanceId).filter(Boolean)).toEqual(
            expect.arrayContaining(['dest-1', 'dest-2'])
        )
        expect(asked.find((r: any) => r.instanceIds)?.instanceIds).toEqual(['schema-1', 'schema-2'])
        // The query interpolates `breakdownBy` with no fallback, so omitting it emits
        // `undefined AS breakdown` and the whole chart fails to load. This asserted the
        // omission before, which is how that shipped.
        expect(asked.every((r: any) => !!r.breakdownBy)).toBe(true)
        // Both bounds go straight into `toDateTime(...)`, so a relative string or a missing
        // `dateTo` makes the query throw instead of returning rows.
        asked.forEach((r: any) => {
            expect(Date.parse(r.dateFrom)).not.toBeNaN()
            expect(Date.parse(r.dateTo)).not.toBeNaN()
            expect(Date.parse(r.dateFrom)).toBeLessThan(Date.parse(r.dateTo))
        })
    })

    it('leaves webhook tables out of the health list', async () => {
        // A webhook table is pushed to on the vendor's schedule, never pulled on ours, so it has
        // no last sync and cannot have stopped. A real project had 16 of them crowding the list.
        api.dataWarehouseDataHealthIssuesRetrieve.mockResolvedValue({
            count: 2,
            results: [
                issue({ id: 'a', type: 'external_data_sync', sync_type: 'webhook' }),
                issue({ id: 'b', type: 'external_data_sync', sync_type: 'incremental' }),
            ],
        })

        await expectLogic(logic, () => logic.actions.loadHealthIssues()).toFinishAllListeners()

        expect(logic.values.issuesBySeverity.map((i: any) => i.id)).toEqual(['b'])
    })

    it('stops tracking only the tables PostHog turned off, then reloads the health list', async () => {
        const halted = issue({ id: 'halted', status: 'disabled', user_access_level: 'editor' })
        const others = [
            issue({ id: 'read-only', status: 'disabled', user_access_level: 'viewer' }),
            issue({ id: 'retrying', status: 'failed' }),
            issue({ id: 'over-limit', status: 'billing_limit' }),
            issue({ id: 'source', type: 'source', status: 'disabled' }),
        ]
        api.dataWarehouseDataHealthIssuesRetrieve.mockResolvedValue({ count: 5, results: [halted, ...others] })
        await expectLogic(logic, () => logic.actions.loadHealthIssues()).toFinishAllListeners()
        expect(logic.values.hasStoppableIssues).toBe(true)
        wsApi.externalDataSchemasPartialUpdate.mockResolvedValue({})
        const remaining = others.filter((other) => other.id !== 'read-only')
        api.dataWarehouseDataHealthIssuesRetrieve.mockResolvedValue({ count: 3, results: remaining })
        const capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)

        await expectLogic(logic, () =>
            logic.actions.stopTracking([halted, ...others] as any, 'bulk_selection')
        ).toFinishAllListeners()

        expect(wsApi.externalDataSchemasPartialUpdate.mock.calls).toEqual([
            [expect.any(String), 'halted', { should_sync: false }],
        ])
        expect(logic.values.issuesBySeverity.map((i: any) => i.id)).toEqual(['retrying', 'over-limit', 'source'])
        expect(logic.values.hasStoppableIssues).toBe(false)
        expect(capture).toHaveBeenCalledWith(
            'warehouse_sync_tracking_stopped',
            expect.objectContaining({ entry: 'bulk_selection', count: 1, failed_count: 0 })
        )
        capture.mockRestore()
    })

    it('keeps at most five stops in flight across stops, sends one per table, and moves on past a failure', async () => {
        const halted = ['a', 'b', 'c', 'd', 'e', 'f', 'g'].map((id) =>
            issue({ id, status: 'disabled', user_access_level: 'editor' })
        )
        const pending: Settle[] = []
        wsApi.externalDataSchemasPartialUpdate.mockImplementation(
            () => new Promise((resolve, reject) => pending.push({ resolve, reject }))
        )

        logic.actions.stopTracking(halted.slice(0, 6) as any, 'bulk_selection')
        logic.actions.stopTracking([halted[0]] as any, 'row')
        logic.actions.stopTracking([halted[6]] as any, 'row')
        await new Promise((resolve) => setTimeout(resolve, 0))

        expect(wsApi.externalDataSchemasPartialUpdate).toHaveBeenCalledTimes(5)
        expect(logic.values.stoppingTrackingIds).toEqual(['a', 'b', 'c', 'd', 'e', 'f', 'g'])
        pending.shift()!.reject(new ApiError('Non-OK response (status 500: )', 500))
        await new Promise((resolve) => setTimeout(resolve, 0))
        while (pending.length > 0) {
            pending.shift()!.resolve({})
            await new Promise((resolve) => setTimeout(resolve, 0))
        }
        await expectLogic(logic).toFinishAllListeners()
        expect(wsApi.externalDataSchemasPartialUpdate.mock.calls.map(([, id]: [string, string]) => id).sort()).toEqual([
            'a',
            'b',
            'c',
            'd',
            'e',
            'f',
            'g',
        ])
        expect(logic.values.stoppingTrackingIds).toEqual([])
    })

    it('reports the tables it could not stop and frees their buttons', async () => {
        const stops = issue({ id: 'stops', status: 'disabled', user_access_level: 'editor' })
        const refused = issue({ id: 'refused', status: 'disabled', user_access_level: 'editor' })
        wsApi.externalDataSchemasPartialUpdate.mockImplementation(async (_: string, id: string) => {
            if (id === 'refused') {
                throw new ApiError('Non-OK response (status 403: )', 403, undefined, {
                    detail: 'You do not have permission to perform this action.',
                })
            }
            return {}
        })
        const error = jest.spyOn(lemonToast, 'error').mockImplementation(() => '')
        const capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
        api.dataWarehouseDataHealthIssuesRetrieve.mockClear()

        await expectLogic(logic, () =>
            logic.actions.stopTracking([stops, refused] as any, 'bulk_selection')
        ).toFinishAllListeners()

        expect(error).toHaveBeenCalledWith(
            expect.stringMatching(
                /^Stopped tracking 1\stable\. Couldn't stop tracking 1\stable\. You do not have permission to perform this action\.$/
            )
        )
        expect(capture).toHaveBeenCalledWith(
            'warehouse_sync_tracking_stopped',
            expect.objectContaining({ count: 1, failed_count: 1 })
        )
        expect(logic.values.stoppingTrackingIds).toEqual([])
        expect(logic.values.accessDenied).toBe(false)
        expect(api.dataWarehouseDataHealthIssuesRetrieve).toHaveBeenCalledTimes(1)
        error.mockRestore()
        capture.mockRestore()
    })

    it('keeps the newest health answer when an older poll lands after it', async () => {
        const pending: Settle[] = []
        api.dataWarehouseDataHealthIssuesRetrieve.mockImplementation(
            () => new Promise((resolve, reject) => pending.push({ resolve, reject }))
        )
        logic.actions.loadHealthIssues()
        logic.actions.loadHealthIssues()
        const [older, newer] = pending.slice(-2)

        newer.resolve({ count: 0, results: [] })
        await new Promise((resolve) => setTimeout(resolve, 0))
        older.resolve({ count: 1, results: [issue({ id: 'stale', status: 'disabled' })] })
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.issuesBySeverity).toEqual([])
    })

    it('asks the runs endpoint for imports only', async () => {
        // The endpoint answers for the whole warehouse and pages by time. A team with enough
        // failing views filled every page with them, so this list rendered empty.
        await expectLogic(logic).toFinishAllListeners()

        expect(api.dataWarehouseCompletedActivityRetrieve).toHaveBeenCalledWith(
            expect.anything(),
            expect.objectContaining({ outcome: 'all', kind: 'import' })
        )
    })

    it('counts only the tables switched on across every page', async () => {
        logic.unmount()
        wsApi.externalDataSourcesList.mockReset()
        wsApi.externalDataSourcesList
            .mockResolvedValueOnce({
                next: '/api/projects/1/external_data_sources/?limit=100&offset=2',
                results: [
                    { id: 'a', schemas: [{ should_sync: true }, { should_sync: false }] },
                    { id: 'b', schemas: [] },
                ],
            })
            .mockResolvedValueOnce({
                next: null,
                results: [{ id: 'c', schemas: [{ should_sync: true }, { should_sync: true }] }],
            })

        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.syncingTableCount).toEqual(3)
        expect(wsApi.externalDataSourcesList).toHaveBeenNthCalledWith(1, expect.anything(), { limit: 100, offset: 0 })
        expect(wsApi.externalDataSourcesList).toHaveBeenNthCalledWith(2, expect.anything(), { limit: 100, offset: 2 })
    })

    it.each([
        { outcome: 'succeeds', settle: (load: Settle): void => load.resolve(response('first')) },
        { outcome: 'fails', settle: (load: Settle): void => load.reject(new ApiError('Too many queries', 429)) },
    ])('keeps the newer window when an older destination load $outcome last', async ({ settle }) => {
        logic.unmount()
        wsApi.externalDataDestinationsList.mockResolvedValue({
            results: [{ id: 'pg', name: 'Analytics Postgres', type: 'Postgres' }],
        })
        let firstLoad: Settle | undefined
        let firstLoadSignal: AbortSignal | undefined
        metrics.loadAppMetricsTimeSeries
            .mockImplementationOnce((_request: unknown, _timezone: string, signal: AbortSignal) => {
                firstLoadSignal = signal
                return new Promise((resolve, reject) => (firstLoad = { resolve, reject }))
            })
            .mockResolvedValue(response('newer'))

        initKeaTests()
        logic = pipelineOverviewSceneLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadDestinationRowSeries'])
        await expectLogic(logic, () => logic.actions.setWindow(30)).toDispatchActions([
            'loadDestinationRowSeriesSuccess',
        ])
        expect(firstLoadSignal?.aborted).toBe(true)
        settle(firstLoad!)
        await expectLogic(logic).toFinishAllListeners()

        await expectLogic(logic).toNotHaveDispatchedActions(['loadDestinationRowSeriesFailure'])
        expect(logic.values.destinationRowSeries?.labels).toEqual(['newer'])
    })

    it('stops the other destination queries when one of them fails', async () => {
        logic.unmount()
        wsApi.externalDataDestinationsList.mockResolvedValue({
            results: [
                { id: 'pg', name: 'Analytics Postgres', type: 'Postgres' },
                { id: 'bq', name: 'BigQuery', type: 'BigQuery' },
            ],
        })
        let pendingSignal: AbortSignal | undefined
        metrics.loadAppMetricsTimeSeries
            .mockRejectedValueOnce(new ApiError('Too many queries', 429))
            .mockImplementationOnce((_request: unknown, _timezone: string, signal: AbortSignal) => {
                pendingSignal = signal
                return new Promise(() => {})
            })

        initKeaTests()
        logic = pipelineOverviewSceneLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadDestinationRowSeriesFailure'])

        expect(pendingSignal?.aborted).toBe(true)
    })

    it('gives the warehouse whatever the other destinations did not take', async () => {
        // Runs that resolve to the warehouse alone report no destination, so those rows only
        // exist in the schema-keyed total. Reading the warehouse series directly showed almost
        // nothing on a project that had synced billions of rows.
        logic.unmount()
        wsApi.externalDataDestinationsList.mockResolvedValue({
            results: [
                { id: 'wh', name: 'PostHog warehouse', type: 'PostHogWarehouse' },
                { id: 'pg', name: 'Analytics Postgres', type: 'Postgres' },
            ],
        })
        wsApi.externalDataSourcesList.mockResolvedValue({
            results: [{ id: 'source-1', schemas: [{ id: 'schema-1' }] }],
        })
        metrics.loadAppMetricsTimeSeries.mockImplementation(async (request: any) => ({
            labels: ['2026-10-01', '2026-10-02'],
            interval: 'day',
            timezone: 'UTC',
            // The warehouse reports nothing of its own; Postgres took 20 of the 100 total.
            series:
                request.instanceId === 'pg'
                    ? [{ name: 'pg', values: [20, 20] }]
                    : request.instanceId === 'wh'
                      ? [{ name: 'wh', values: [0, 0] }]
                      : [{ name: 'rows_synced', values: [100, 100] }],
        }))

        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        const byLabel = Object.fromEntries(logic.values.rowsByDestination.map((s: any) => [s.label, s.data]))
        expect(byLabel['PostHog warehouse']).toEqual([80, 80])
        expect(byLabel['Analytics Postgres']).toEqual([20, 20])
    })

    it.each([
        // The body is empty on the denied sessions we see, so the error has a status and no code.
        { refused: 'the warehouse', status: 403, denied: true },
        { refused: 'the warehouse', status: 500, denied: false },
        // A user can lack access to sources alone, and the rest of the scene still works for them.
        { refused: 'the sources list', status: 403, denied: false },
    ])('when $refused answers $status, denies the scene: $denied', async ({ refused, status, denied }) => {
        logic.unmount()
        const refusal = new ApiError(`Non-OK response (status ${status}: )`, status)
        const requests =
            refused === 'the warehouse'
                ? [
                      api.dataWarehouseJobStatsRetrieve,
                      api.dataWarehouseTotalRowsStatsRetrieve,
                      api.dataWarehouseDataHealthIssuesRetrieve,
                      api.dataWarehouseCompletedActivityRetrieve,
                      api.dataWarehouseRunningActivityRetrieve,
                  ]
                : [wsApi.externalDataSourcesList]
        for (const request of requests) {
            request.mockRejectedValue(refusal)
        }
        const captureException = jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as any)
        // Only the poll is faked. `toFinishAllListeners` waits on real timeouts.
        jest.useFakeTimers({ doNotFake: ['setTimeout', 'clearTimeout', 'setImmediate', 'nextTick', 'queueMicrotask'] })
        try {
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.accessDenied).toBe(denied)
            // The scene renders a warehouse refusal itself, so only the other failures are reported.
            expect(captureException.mock.calls.length > 0).toBe(!denied)

            api.dataWarehouseJobStatsRetrieve.mockClear()
            jest.advanceTimersByTime(3 * 30_000)
            await expectLogic(logic).toFinishAllListeners()

            expect(api.dataWarehouseJobStatsRetrieve).toHaveBeenCalledTimes(denied ? 0 : 3)
        } finally {
            jest.useRealTimers()
            captureException.mockRestore()
        }
    })
})
