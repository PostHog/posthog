import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'
import { createElement } from 'react'

import api, { ApiConfig } from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { DataWarehouseSavedQueryOrigin } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { DataModelingJobsListEngine } from 'products/data_warehouse/frontend/generated/api.schemas'
import { MaterializationRunActions } from 'products/data_warehouse/frontend/shared/components/MaterializationRunActions'

import { dataWarehouseViewsLogic } from './dataWarehouseViewsLogic'
import { materializationJobsLogic } from './materializationJobsLogic'
import { MaterializationStatusPanel } from './MaterializationStatusPanel'
import { SyncFrequencyValue } from './SyncFrequencySelect'

const ELIGIBLE_CHECK = {
    eligible: true,
    key_candidates: ['timestamp', 'id'],
    unique_key_candidates: ['timestamp', 'id', 'event'],
    key_candidate_types: { timestamp: 'datetime', id: 'integer', event: 'string' },
    blockers: [],
    warnings: [],
}

describe('materializationJobsLogic', () => {
    // Role+name queries walk the whole rendered DOM; the buttons carry a data-attr, so query that.
    const buttonByAttr = (attr: string): HTMLElement => {
        const button = document.querySelector(`[data-attr="${attr}"]`)
        if (!button) {
            throw new Error(`No button with data-attr="${attr}"`)
        }
        return button as HTMLElement
    }

    const setDocumentHidden = (hidden: boolean): void => {
        Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
        document.dispatchEvent(new Event('visibilitychange'))
    }

    const NO_REBUILD = { rebuilds: false, history_reset_required: false, history_reset_reason: null }
    let logic: ReturnType<typeof materializationJobsLogic.build>
    let checkCalls = 0
    // Read on every saved-query fetch, so a test can move the saved cadence between reloads.
    let savedSyncFrequency: string | null = null

    // A plain config builder, not a wrapper around useMocks: a helper calling a use*-named
    // function trips react-hooks/rules-of-hooks in lint.
    function apiMocks({
        isMaterialized,
        incremental = null,
        savedQueryExtras,
    }: {
        isMaterialized: boolean
        incremental?: Record<string, any> | null
        savedQueryExtras?: Record<string, any>
    }): Parameters<typeof useMocks>[0] {
        return {
            get: {
                '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                    200,
                    {
                        id: 'view-1',
                        name: 'v1',
                        user_access_level: 'editor',
                        is_materialized: isMaterialized,
                        sync_frequency: savedSyncFrequency,
                        incremental,
                        query: { kind: 'HogQLQuery', query: 'SELECT timestamp, id FROM events' },
                        ...savedQueryExtras,
                    },
                ],
                '/api/projects/:team_id/data_modeling_jobs/': { results: [], count: 0 },
                '/api/projects/:team_id/data_modeling_nodes/:id/': [404, { detail: 'Not found' }],
            },
            post: {
                '/api/environments/:team_id/warehouse_saved_queries/check_incremental/': () => {
                    checkCalls += 1
                    return [200, ELIGIBLE_CHECK]
                },
                '/api/environments/:team_id/warehouse_saved_queries/:id/check_materialization_change/': [
                    200,
                    NO_REBUILD,
                ],
            },
        }
    }

    beforeEach(() => {
        checkCalls = 0
        savedSyncFrequency = null
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
        logic?.unmount()
        jest.useRealTimers()
        delete (document as { hidden?: boolean }).hidden
    })

    it.each([
        ['shows a first run with incremental settings', 'full_refresh', 'first run', true],
        ['shows a completed incremental run', 'incremental', null, true],
        ['hides full-refresh-only history', 'full_refresh', 'not configured for incremental materialization', false],
        ['shows a history-keeping run', 'snapshot', null, true],
    ])('%s', async (_name, runMode, fullRefreshReason, showsRefreshMode) => {
        const mocks = apiMocks({
            isMaterialized: true,
            incremental: {
                enabled: false,
                unique_key: ['day'],
                incremental_key: 'day',
            },
            // A history-keeping model has no incremental history, and still shows the column.
            savedQueryExtras:
                runMode === 'snapshot'
                    ? { has_incremental_history: false, snapshot: { strategy: 'check', unique_key: ['day'] } }
                    : { has_incremental_history: showsRefreshMode },
        })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = [
            200,
            {
                count: 1,
                results: [
                    {
                        id: 'run-1',
                        status: 'Completed',
                        run_mode: runMode,
                        full_refresh_reason: fullRefreshReason,
                        rows_materialized: 20,
                    },
                ],
            },
        ]
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadDataModelingJobsSuccess'])

        render(
            createElement(MaterializationStatusPanel, {
                viewId: 'view-1',
                showRunActions: false,
                showStatusSummary: false,
            })
        )

        // The settings section carries the same heading text, so match the table header cell itself.
        const showsRefreshModeColumn = Array.from(document.querySelectorAll('th')).some(
            (header) => header.textContent?.trim() === 'Refresh mode'
        )
        expect(showsRefreshModeColumn).toBe(showsRefreshMode)
        if (fullRefreshReason === 'first run') {
            expect(screen.getByText('First run')).toBeTruthy()
        }
        if (runMode === 'incremental') {
            expect(screen.getByText('Incremental')).toBeTruthy()
        }
        if (runMode === 'snapshot') {
            expect(screen.getByText('Snapshot')).toBeTruthy()
        }
    })

    it('shows the failed run status without a detached error tag', async () => {
        const mocks = apiMocks({
            isMaterialized: true,
            savedQueryExtras: { status: 'Failed', latest_error: 'Query failed' },
        })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = [
            200,
            {
                count: 1,
                results: [{ id: 'run-1', status: 'Failed', error: 'Query failed' }],
            },
        ]
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadDataModelingJobsSuccess'])

        render(createElement(MaterializationStatusPanel, { viewId: 'view-1', showRunActions: false }))

        expect(screen.getByText('Last run')).toBeTruthy()
        expect(screen.getAllByText('Failed').length).toBeGreaterThan(0)
        expect(screen.getByLabelText('Failed. Query failed')).toBeTruthy()
        expect(screen.getByText('Materialization').parentElement?.children).toHaveLength(1)
    })

    it('loads managed warehouse run history without changing the ClickHouse status data', async () => {
        const requests: URLSearchParams[] = []
        const mocks = apiMocks({ isMaterialized: true })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = (req) => {
            const params = new URL(req.request.url).searchParams
            requests.push(params)
            return [200, { count: 0, results: [] }]
        }
        useMocks(mocks)
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.MANAGED_TRINO_QUERY], {
            [FEATURE_FLAGS.MANAGED_TRINO_QUERY]: true,
        })
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadDataModelingJobsSuccess'])

        render(createElement(MaterializationStatusPanel, { viewId: 'view-1', showRunActions: false }))
        expect(document.querySelector('[data-attr="materialization-run-history-engine-filter"]')).toBeTruthy()

        await expectLogic(logic, () =>
            logic.actions.setSelectedRunHistoryEngine(DataModelingJobsListEngine.ManagedWarehouse)
        ).toDispatchActions(['loadRunHistoryJobsSuccess'])

        expect(requests.at(-1)?.get('all_engines')).toBe('true')
        expect(requests.at(-1)?.get('engine')).toBe('managed_warehouse')
        expect(logic.values.dataModelingJobs).toEqual({ count: 0, results: [] })
    })

    it('refreshes the selected managed warehouse history during status refreshes and polling', async () => {
        jest.useFakeTimers()
        const managedRequests: URLSearchParams[] = []
        const mocks = apiMocks({ isMaterialized: true })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = (req) => {
            const params = new URL(req.request.url).searchParams
            if (params.get('engine') === 'managed_warehouse') {
                managedRequests.push(params)
            }
            return [200, { count: 0, results: [] }]
        }
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await jest.advanceTimersByTimeAsync(0)

        logic.actions.setSelectedRunHistoryEngine(DataModelingJobsListEngine.ManagedWarehouse)
        await jest.advanceTimersByTimeAsync(0)
        const requestsAfterSelection = managedRequests.length

        logic.actions.refreshMaterialization()
        await jest.advanceTimersByTimeAsync(0)
        expect(managedRequests).toHaveLength(requestsAfterSelection + 1)

        logic.actions.scheduleJobsRefresh(100)
        await jest.advanceTimersByTimeAsync(100)
        expect(managedRequests).toHaveLength(requestsAfterSelection + 2)
    })

    it('pages through older runs without changing the latest run or growing polling requests', async () => {
        const mocks = apiMocks({ isMaterialized: true })
        const requests: string[] = []
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = (req) => {
            const params = new URL(req.request.url).searchParams
            const offset = Number(params.get('offset'))
            // The last-successful-sync lookup is a separate, status-filtered request; this test is about
            // the history pages, so only those are recorded.
            if (!params.get('status')) {
                requests.push(`${params.get('limit')}:${offset}`)
            }
            return [
                200,
                {
                    count: 21,
                    next: offset < 20 ? '/next' : null,
                    results: [{ id: `run-${offset}`, status: offset === 0 ? 'Running' : 'Failed' }],
                },
            ]
        }
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadDataModelingJobsSuccess'])
        await expectLogic(logic, () => logic.actions.setJobsPage(2)).toDispatchActions(['loadOlderJobsPageSuccess'])
        expect(logic.values.jobsPageResults?.results.map((job) => job.id)).toEqual(['run-10'])
        expect(logic.values.dataModelingJobs?.results[0].status).toBe('Running')
        await expectLogic(logic, () => logic.actions.loadDataModelingJobs()).toDispatchActions([
            'loadDataModelingJobsSuccess',
        ])
        expect(logic.values.jobsPage).toBe(2)
        expect(logic.values.jobsPageResults?.results.map((job) => job.id)).toEqual(['run-10'])
        await expectLogic(logic, () => logic.actions.setJobsPage(1)).toDispatchActions(['loadDataModelingJobsSuccess'])
        expect(logic.values.jobsPageResults?.results.map((job) => job.id)).toEqual(['run-0'])
        expect(requests).toEqual(['10:0', '10:10', '10:0', '10:0'])
    })

    it('does not show a cached older page for another engine', async () => {
        const mocks = apiMocks({ isMaterialized: true })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = (req) => {
            const params = new URL(req.request.url).searchParams
            const engine = params.get('engine') ?? 'clickhouse'
            const offset = Number(params.get('offset'))
            return [
                200,
                {
                    count: 20,
                    next: null,
                    results: [{ id: `${engine}-${offset}`, status: 'Completed', engine }],
                },
            ]
        }
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadDataModelingJobsSuccess'])
        await expectLogic(logic, () => logic.actions.setJobsPage(2)).toDispatchActions(['loadOlderJobsPageSuccess'])
        expect(logic.values.jobsPageResults?.results[0].id).toBe('clickhouse-10')

        await expectLogic(logic, () => {
            logic.actions.setSelectedRunHistoryEngine(DataModelingJobsListEngine.ManagedWarehouse)
            logic.actions.setJobsPage(2)
            expect(logic.values.jobsPageResults).toBeNull()
            expect(logic.values.runHistoryLoading).toBe(true)
        }).toDispatchActions(['loadOlderJobsPageSuccess'])

        expect(logic.values.jobsPageResults?.results[0].id).toBe('managed_warehouse-10')
    })

    it('keeps cached page-one history visible after a refresh error', async () => {
        const mocks = apiMocks({ isMaterialized: true })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = [
            200,
            { count: 1, results: [{ id: 'run-1', status: 'Completed' }] },
        ]
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadDataModelingJobsSuccess'])
        render(createElement(MaterializationStatusPanel, { viewId: 'view-1', showRunActions: false }))

        act(() => logic.actions.loadDataModelingJobsFailure('Refresh failed'))

        expect(screen.getByText("Couldn't load runs. Use Refresh runs to try again.")).toBeTruthy()
        expect(screen.getAllByText('Completed').length).toBeGreaterThan(0)
    })

    // Regression: the run history only holds the ten newest runs, so a view whose recent runs all
    // failed still serves the data an older completed run built. That timestamp must survive.
    it.each([
        ['every recent run failed', 'Failed', '2026-09-01T10:00:00Z', 1],
        ['a recent run completed', 'Completed', '2026-09-10T10:00:00Z', 0],
    ])('reports the last successful sync when %s', async (_name, status, expected, expectedLookups) => {
        let lookups = 0
        const mocks = apiMocks({ isMaterialized: true })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = (req) => {
            if (new URL(req.request.url).searchParams.get('status') === 'Completed') {
                lookups += 1
                return [200, { count: 1, results: [{ id: 'old', status: 'Completed', last_run_at: expected }] }]
            }
            return [200, { count: 1, results: [{ id: 'recent', status, last_run_at: '2026-09-10T10:00:00Z' }] }]
        }
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadDataModelingJobsSuccess']).toFinishAllListeners()
        expect(logic.values.lastSuccessfulSyncAt).toBe(expected)
        expect(lookups).toBe(expectedLookups)
    })

    it.each([false, true])(
        'offers deletion for a materialized=%s view and clears the pending state after success',
        async (isMaterialized) => {
            const mocks = apiMocks({ isMaterialized })
            mocks.delete = { '/api/environments/:team_id/warehouse_saved_queries/:id/': [204] }
            useMocks(mocks)
            logic = materializationJobsLogic({ viewId: 'view-1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadDataModelingJobsSuccess'])
            render(createElement(MaterializationRunActions, { viewId: 'view-1' }))
            fireEvent.click(
                buttonByAttr(isMaterialized ? 'node-detail-materialization-actions' : 'node-detail-view-actions')
            )
            const label = isMaterialized ? 'Delete materialized view' : 'Delete view'
            fireEvent.click(screen.getByText(label))
            await expectLogic(logic, () => {
                fireEvent.click(screen.getAllByText(label).at(-1)!)
            }).toDispatchActions(['deleteDataWarehouseSavedQuerySuccess'])
            expect(logic.values.deletingView).toBe(false)
        }
    )

    it('keeps a view open and allows retry when deletion fails', async () => {
        const mocks = apiMocks({ isMaterialized: true })
        mocks.delete = {
            '/api/environments/:team_id/warehouse_saved_queries/:id/': [500, { detail: 'Could not delete view' }],
        }
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess'])
        const path = router.values.location.pathname
        await expectLogic(logic, () => logic.actions.deleteView()).toDispatchActions([
            'deleteDataWarehouseSavedQueryFailure',
        ])
        expect(logic.values.deletingView).toBe(false)
        expect(router.values.location.pathname).toBe(path)
    })

    it('reloads the view list after a resume so the sidebar clears its paused icon', async () => {
        const mocks = apiMocks({ isMaterialized: true })
        mocks.post!['/api/projects/:team_id/warehouse_saved_queries/:id/resume/'] = [200, { resumed: true }]
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess'])
        await expectLogic(logic, () => logic.actions.resumeMaterialization()).toDispatchActions([
            'loadDataWarehouseSavedQueries',
        ])
    })

    it.each([
        ['the observed run ends', { id: 'run-1', status: 'Running' }, { id: 'run-1', status: 'Failed' }],
        ['a run fails between polls', { id: 'run-1', status: 'Completed' }, { id: 'run-2', status: 'Failed' }],
        ['a run succeeds between polls', { id: 'run-1', status: 'Failed' }, { id: 'run-2', status: 'Completed' }],
    ])('reloads the view list once when %s, not on every poll', async (_name, before, after) => {
        let newestJob = before
        const mocks = apiMocks({ isMaterialized: true })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = () => [200, { count: 1, results: [newestJob] }]
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadDataModelingJobsSuccess'])
        await expectLogic(logic, () => logic.actions.loadDataModelingJobs())
            .toDispatchActions(['loadDataModelingJobsSuccess'])
            .toNotHaveDispatchedActions(['loadDataWarehouseSavedQueries'])
        newestJob = after
        await expectLogic(logic, () => logic.actions.loadDataModelingJobs()).toDispatchActions([
            'loadDataModelingJobsSuccess',
            'loadDataWarehouseSavedQueries',
        ])
        await expectLogic(logic, () => logic.actions.loadDataModelingJobs())
            .toDispatchActions(['loadDataModelingJobsSuccess'])
            .toNotHaveDispatchedActions(['loadDataWarehouseSavedQueries'])
    })

    // Another product owns these views: a managed viewset refuses the delete outright, and deleting
    // an endpoint-origin view breaks the endpoint it serves. The SQL editor renders the actions
    // without the endpoint `kind`, so the saved query has to carry the signal.
    it.each([
        ['a managed viewset', { managed_viewset_kind: 'revenue_analytics' }],
        ['an endpoint', { origin: DataWarehouseSavedQueryOrigin.ENDPOINT }],
    ])('blocks deletion for a view owned by %s', async (_name, savedQueryExtras) => {
        useMocks(apiMocks({ isMaterialized: true, savedQueryExtras }))
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadDataModelingJobsSuccess'])
        render(createElement(MaterializationRunActions, { viewId: 'view-1' }))
        fireEvent.click(buttonByAttr('node-detail-materialization-actions'))
        expect(buttonByAttr('node-detail-delete-view').getAttribute('aria-disabled')).toBe('true')
    })

    // Regression: the run check reads the loaded run list, which is empty both when nothing runs and
    // when the runs have not arrived. The saved query can arrive first, and deleting through that
    // window leaves a run writing to a view that is gone. A run started there has no earlier job to
    // tell its own job apart from, so it would stop waiting on the first job it sees.
    it('blocks deletion and runs until the run state is known and re-enables them when runs cannot load', async () => {
        let fail = false
        const mocks = apiMocks({ isMaterialized: true })
        let releaseJobs!: () => void
        const held = new Promise<void>((resolve) => {
            releaseJobs = resolve
        })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = async () => {
            await held
            return fail ? [500, { detail: 'Unavailable' }] : [200, { results: [], count: 0 }]
        }
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess'])
        render(createElement(MaterializationRunActions, { viewId: 'view-1' }))
        fireEvent.click(buttonByAttr('node-detail-materialization-actions'))
        expect(buttonByAttr('node-detail-delete-view').getAttribute('aria-disabled')).toBe('true')
        expect(buttonByAttr('node-detail-sync-now').getAttribute('aria-disabled')).toBe('true')

        fail = true
        releaseJobs()
        await expectLogic(logic).toDispatchActions(['loadDataModelingJobsFailure']).toFinishAllListeners()
        expect(buttonByAttr('node-detail-delete-view').getAttribute('aria-disabled')).not.toBe('true')
        expect(buttonByAttr('node-detail-sync-now').getAttribute('aria-disabled')).not.toBe('true')
    })

    // Regression: the saved query reloads on every jobs poll. Without the once-per-mount guard the
    // eligibility check fires on each poll, hammering a parse-heavy endpoint. And without the key
    // default, enabling incremental starts from an empty picker.
    it('runs the eligibility check once for an unmaterialized view and defaults the key', async () => {
        useMocks(apiMocks({ isMaterialized: false }))
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadIncrementalCheckSuccess'])
        expect(checkCalls).toBe(1)
        expect(logic.values.incrementalCheck).toEqual(ELIGIBLE_CHECK)
        expect(logic.values.incrementalDraft.incrementalKey).toBe('timestamp')

        // A later poll reloads the saved query; the check must not fire again.
        logic.actions.loadSavedQuery()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess']).toFinishAllListeners()
        expect(checkCalls).toBe(1)
    })

    it('shows a refresh mode loading state while the eligibility check runs', async () => {
        let releaseCheck!: () => void
        const heldCheck = new Promise<void>((resolve) => {
            releaseCheck = resolve
        })
        const mocks = apiMocks({ isMaterialized: true })
        mocks.post!['/api/environments/:team_id/warehouse_saved_queries/check_incremental/'] = async () => {
            await heldCheck
            return [200, ELIGIBLE_CHECK]
        }
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess'])
        render(
            createElement(MaterializationStatusPanel, {
                viewId: 'view-1',
                showRunActions: false,
                showStatusSummary: false,
            })
        )

        expect(screen.getByText('Refresh mode')).toBeTruthy()
        expect(document.querySelector('[data-attr="materialization-refresh-mode-loading"]')).toBeTruthy()

        releaseCheck()
        await expectLogic(logic).toDispatchActions(['loadIncrementalCheckSuccess']).toFinishAllListeners()
        expect(document.querySelector('[data-attr="materialization-refresh-mode-loading"]')).toBeNull()
    })

    // Regression: a rejected eligibility check used to surface as a "Load incremental check failed"
    // toast on a healthy materialized view. A 4xx is an expected refusal and is not retried; a 5xx is
    // ours to record, and the next savedQuery reload (every jobs poll) retries it.
    it.each([
        [400, { type: 'validation_error', detail: 'Query is not valid.' }, 0, 1],
        [500, { type: 'server_error', detail: 'Something went wrong.' }, 1, 2],
    ])(
        'treats a %s from the eligibility check as "no incremental option" instead of failing',
        async (status, body, captured, checksAfterReload) => {
            const captureException = jest.spyOn(posthog, 'captureException').mockImplementation(() => {})
            let checkCalls = 0
            const mocks = apiMocks({ isMaterialized: true })
            mocks.post = {
                '/api/environments/:team_id/warehouse_saved_queries/check_incremental/': () => {
                    checkCalls += 1
                    return [status, body]
                },
            }
            useMocks(mocks)
            logic = materializationJobsLogic({ viewId: 'view-1' })
            logic.mount()

            await expectLogic(logic)
                .toDispatchActions(['loadIncrementalCheck', 'loadIncrementalCheckSuccess'])
                .toNotHaveDispatchedActions(['loadIncrementalCheckFailure'])
            expect(logic.values.incrementalCheck).toBeNull()
            expect(captureException).toHaveBeenCalledTimes(captured)

            logic.actions.loadSavedQuery()
            await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess']).toFinishAllListeners()
            expect(checkCalls).toBe(checksAfterReload)
        }
    )

    it('does not run the eligibility check when the surface is an endpoint', async () => {
        useMocks(apiMocks({ isMaterialized: false }))
        logic = materializationJobsLogic({ viewId: 'view-1', kind: 'endpoint' })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess']).toFinishAllListeners()
        expect(checkCalls).toBe(0)
    })

    it.each([
        ['endpoint', 'endpoint' as const, false],
        ['untouched draft', 'view' as const, false],
        ['explicit full refresh', 'view' as const, true],
    ])('preserves stored incremental settings unless edited: %s', async (_name, kind, edited) => {
        const incremental = { enabled: true, incremental_key: 'id', unique_key: ['id'], lookback_seconds: 0 }
        const updates: unknown[] = []
        let materializations = 0
        useMocks({
            ...apiMocks({ isMaterialized: false, incremental }),
            patch: {
                '/api/environments/:team_id/warehouse_saved_queries/:id/': async ({ request }) => {
                    updates.push(await request.json())
                    return [200, { id: 'view-1' }]
                },
            },
            post: {
                '/api/environments/:team_id/warehouse_saved_queries/check_incremental/': ELIGIBLE_CHECK,
                '/api/projects/:team_id/warehouse_saved_queries/:id/materialize/': () => {
                    materializations++
                    return [200, {}]
                },
            },
        })
        logic = materializationJobsLogic({ viewId: 'view-1', kind })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess']).toFinishAllListeners()
        if (edited) {
            logic.actions.setIncrementalDraft({ enabled: false })
        }
        render(createElement(MaterializationRunActions, { viewId: 'view-1', kind }))
        await expectLogic(logic).toFinishAllListeners()
        expect(buttonByAttr('node-detail-materialize').getAttribute('aria-disabled')).not.toBe('true')
        await expectLogic(dataWarehouseViewsLogic(), () => {
            fireEvent.click(buttonByAttr('node-detail-materialize'))
        })
            .toDispatchActions(['materializeDataWarehouseSavedQuerySuccess'])
            .toFinishAllListeners()
        expect(updates).toEqual(edited ? [{ incremental: null }] : [])
        expect(materializations).toBe(1)
    })

    // Regression: the refresh-mode editor on a materialized view must start from the saved config,
    // not from the empty draft - otherwise it always shows "Full refresh" and offers a no-op save.
    // But a saved-query repoll must not clobber picks the user is in the middle of changing.
    it('seeds the draft from the saved incremental config until the user edits it', async () => {
        useMocks(
            apiMocks({
                isMaterialized: true,
                incremental: { enabled: true, incremental_key: 'id', unique_key: ['id'], lookback_seconds: 3600 },
            })
        )
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadIncrementalCheckSuccess'])
        // Materialized views run the check too: switching modes needs the key candidates.
        expect(checkCalls).toBe(1)
        expect(logic.values.incrementalDraft).toEqual({
            enabled: true,
            incrementalKey: 'id',
            uniqueKey: ['id'],
            lookbackSeconds: 3600,
        })

        logic.actions.setIncrementalDraft({ lookbackSeconds: 0 })
        logic.actions.loadSavedQuery()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess']).toFinishAllListeners()
        expect(logic.values.incrementalDraft.lookbackSeconds).toBe(0)
    })
    it('seeds a history-keeping model as such, and discarding returns to it', async () => {
        useMocks(
            apiMocks({
                isMaterialized: true,
                savedQueryExtras: { snapshot: { strategy: 'check', unique_key: ['id'] } },
            })
        )
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadIncrementalCheckSuccess'])
        expect(logic.values.incrementalDraft).toMatchObject({ enabled: false, snapshot: true, uniqueKey: ['id'] })
        expect(logic.values.hasMaterializationChanges).toBe(false)

        logic.actions.setIncrementalDraft({ snapshot: false })
        expect(logic.values.hasMaterializationChanges).toBe(true)
        logic.actions.discardMaterializationChanges()
        expect(logic.values.incrementalDraft).toMatchObject({ snapshot: true, uniqueKey: ['id'] })
    })

    it('switches an incremental model to keeping history in one request', async () => {
        const submitted: any[] = []
        useMocks({
            ...apiMocks({
                isMaterialized: true,
                incremental: { enabled: true, incremental_key: 'id', unique_key: ['id'], lookback_seconds: 0 },
            }),
            patch: {
                '/api/environments/:team_id/warehouse_saved_queries/:id/': async ({ request }) => {
                    submitted.push(await request.json())
                    return [200, { id: 'view-1' }]
                },
            },
        })
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIncrementalCheckSuccess'])
        logic.actions.setIncrementalDraft({ enabled: false, snapshot: true, uniqueKey: ['id'] })
        await expectLogic(logic, () => logic.actions.saveMaterializationChanges()).toDispatchActions([
            'finishSavingMaterialization',
        ])
        expect(submitted).toHaveLength(1)
        expect(submitted[0]).toMatchObject({
            incremental: null,
            snapshot: { strategy: 'check', unique_key: ['id'] },
        })
    })

    it('asks before a save that deletes history, and sends the confirmation only after it', async () => {
        const submitted: any[] = []
        const mocks = apiMocks({
            isMaterialized: true,
            savedQueryExtras: { snapshot: { strategy: 'check', unique_key: ['id'] } },
        })
        mocks.post!['/api/environments/:team_id/warehouse_saved_queries/:id/check_materialization_change/'] = [
            200,
            {
                rebuilds: false,
                history_reset_required: true,
                history_reset_reason: 'Changing the unique key rebuilds the table.',
            },
        ]
        useMocks({
            ...mocks,
            patch: {
                '/api/environments/:team_id/warehouse_saved_queries/:id/': async ({ request }) => {
                    submitted.push(await request.json())
                    return [200, { id: 'view-1' }]
                },
            },
        })
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadIncrementalCheckSuccess'])
        logic.actions.setIncrementalDraft({ uniqueKey: ['id', 'timestamp'] })

        await expectLogic(logic, () => logic.actions.saveMaterializationChanges()).toDispatchActions([
            'openHistoryResetConfirm',
            'finishSavingMaterialization',
        ])
        expect(submitted).toHaveLength(0)
        expect(logic.values.historyResetConfirmOpen).toBe(true)

        logic.actions.closeHistoryResetConfirm()
        expect(logic.values.historyResetConfirmOpen).toBe(false)
        expect(submitted).toHaveLength(0)

        await expectLogic(logic, () => logic.actions.confirmHistoryReset()).toDispatchActions([
            'finishSavingMaterialization',
        ])
        expect(submitted).toHaveLength(1)
        expect(submitted[0]).toMatchObject({
            snapshot: { strategy: 'check', unique_key: ['id', 'timestamp'] },
            confirm_history_reset: true,
        })
    })

    it.each([
        ['an incremental model with the flag off', false, false, false, false],
        ['an incremental model with the flag on', false, true, true, false],
        ['a history-keeping model with the flag off', true, false, true, true],
    ])('offers keeping history in the panel for %s', async (_name, keepsHistory, flagOn, offered, selected) => {
        useMocks(
            apiMocks({
                isMaterialized: true,
                incremental: keepsHistory
                    ? null
                    : { enabled: true, incremental_key: 'timestamp', unique_key: ['id'], lookback_seconds: 0 },
                savedQueryExtras: keepsHistory ? { snapshot: { strategy: 'check', unique_key: ['id'] } } : {},
            })
        )
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.DATA_MODELING_SNAPSHOT_MATERIALIZATION], {
            [FEATURE_FLAGS.DATA_MODELING_SNAPSHOT_MATERIALIZATION]: flagOn,
        })
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadIncrementalCheckSuccess'])

        render(createElement(MaterializationStatusPanel, { viewId: 'view-1', showRunActions: false }))
        const radio = document.querySelector<HTMLInputElement>('[data-attr="materialization-refresh-mode-snapshot"]')
        expect(!!radio).toBe(offered)
        expect(radio?.checked ?? false).toBe(selected)
        expect(!!document.querySelector('[data-attr="materialization-snapshot-unique-key"]')).toBe(selected)

        if (offered && !selected) {
            act(() => {
                fireEvent.click(radio!)
            })
            expect(logic.values.incrementalDraft).toMatchObject({ enabled: false, snapshot: true })
        }
    })

    it('confirms a history reset from the panel dialog', async () => {
        const submitted: any[] = []
        const mocks = apiMocks({
            isMaterialized: true,
            savedQueryExtras: { snapshot: { strategy: 'check', unique_key: ['id'] } },
        })
        mocks.post!['/api/environments/:team_id/warehouse_saved_queries/:id/check_materialization_change/'] = [
            200,
            { rebuilds: false, history_reset_required: true, history_reset_reason: null },
        ]
        useMocks({
            ...mocks,
            patch: {
                '/api/environments/:team_id/warehouse_saved_queries/:id/': async ({ request }) => {
                    submitted.push(await request.json())
                    return [200, { id: 'view-1' }]
                },
            },
        })
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadIncrementalCheckSuccess'])
        render(createElement(MaterializationStatusPanel, { viewId: 'view-1', showRunActions: false }))
        logic.actions.setIncrementalDraft({ uniqueKey: ['id', 'timestamp'] })
        await expectLogic(logic, () => logic.actions.saveMaterializationChanges()).toDispatchActions([
            'openHistoryResetConfirm',
        ])

        expect(await screen.findByText("Delete this model's history?")).toBeTruthy()
        await expectLogic(logic, () => {
            fireEvent.click(buttonByAttr('materialization-history-reset-confirm')!)
        }).toDispatchActions(['confirmHistoryReset', 'finishSavingMaterialization'])
        expect(submitted).toEqual([expect.objectContaining({ confirm_history_reset: true })])
    })

    it('loads whether a pending change rebuilds the table', async () => {
        const mocks = apiMocks({ isMaterialized: true })
        mocks.post!['/api/environments/:team_id/warehouse_saved_queries/:id/check_materialization_change/'] = [
            200,
            { rebuilds: true, history_reset_required: false, history_reset_reason: null },
        ]
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIncrementalCheckSuccess'])
        await expectLogic(logic, () =>
            logic.actions.setIncrementalDraft({ enabled: true, uniqueKey: ['id'] })
        ).toDispatchActions(['loadMaterializationChangeSuccess'])
        expect(logic.values.materializationChange?.rebuilds).toBe(true)

        logic.actions.discardMaterializationChanges()
        expect(logic.values.materializationChange).toBeNull()
    })

    it('keeps cadence and mode edits through polling and discards both together', async () => {
        useMocks(apiMocks({ isMaterialized: true }))
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIncrementalCheckSuccess'])
        logic.actions.setSyncFrequencyDraft('12hour')
        logic.actions.setIncrementalDraft({ enabled: true, uniqueKey: ['id'] })
        await expectLogic(logic, () => logic.actions.loadSavedQuery()).toDispatchActions(['loadSavedQuerySuccess'])
        expect(logic.values.hasMaterializationChanges).toBe(true)
        expect(logic.values.syncFrequencyDraft).toBe('12hour')
        expect(logic.values.incrementalDraft.enabled).toBe(true)
        logic.actions.discardMaterializationChanges()
        expect(logic.values.hasMaterializationChanges).toBe(false)
        expect(logic.values.syncFrequencyDraft).toBeNull()
        expect(logic.values.incrementalDraft.enabled).toBe(false)
    })

    // The SQL editor's model modal mounts this logic before a view is open, keyed on an empty
    // string, so it can ask whether there are unsaved settings. That instance has to stay inert:
    // without the viewId guards it would fetch an empty id on every editor render.
    it('fetches nothing and reports no changes without a view id', async () => {
        let fetches = 0
        useMocks({
            get: {
                '/api/environments/:team_id/warehouse_saved_queries/:id/': () => {
                    fetches += 1
                    return [200, { id: 'view-1' }]
                },
                '/api/projects/:team_id/data_modeling_jobs/': () => {
                    fetches += 1
                    return [200, { results: [], count: 0 }]
                },
            },
        })
        logic = materializationJobsLogic({ viewId: '' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(fetches).toBe(0)
        expect(logic.values.hasMaterializationChanges).toBe(false)
    })

    it('drops a cadence draft equal to the saved cadence, so a later pause stays paused', async () => {
        savedSyncFrequency = '6hour'
        useMocks(apiMocks({ isMaterialized: true }))
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess'])

        logic.actions.setSyncFrequencyDraft('12hour')
        expect(logic.values.hasMaterializationChanges).toBe(true)
        logic.actions.setSyncFrequencyDraft('6hour')
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.syncFrequencyDraft).toBeNull()

        savedSyncFrequency = 'never'
        await expectLogic(logic, () => logic.actions.loadSavedQuery()).toDispatchActions(['loadSavedQuerySuccess'])
        expect(logic.values.hasMaterializationChanges).toBe(false)
    })

    it.each([200, 500])('saves cadence and mode together and preserves a failed draft (%s)', async (status) => {
        let submitted: any
        useMocks({
            ...apiMocks({ isMaterialized: true }),
            patch: {
                '/api/environments/:team_id/warehouse_saved_queries/:id/': async ({ request }) => {
                    submitted = await request.json()
                    dataWarehouseViewsLogic.actions.updateDataWarehouseSavedQueryFailed('another-view')
                    expect(logic.values.savingMaterialization).toBe(true)
                    return [status, status === 200 ? { id: 'view-1', ...submitted } : { detail: 'Save failed' }]
                },
            },
        })
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIncrementalCheckSuccess'])
        logic.actions.setSyncFrequencyDraft('12hour')
        logic.actions.setIncrementalDraft({ enabled: true, uniqueKey: ['id'] })
        await expectLogic(logic, () => logic.actions.saveMaterializationChanges()).toDispatchActions([
            'finishSavingMaterialization',
        ])
        expect(submitted).toMatchObject({
            sync_frequency: '12hour',
            incremental: { enabled: true, incremental_key: 'timestamp', unique_key: ['id'] },
        })
        expect(logic.values.savingMaterialization).toBe(false)
        expect(logic.values.hasMaterializationChanges).toBe(status !== 200)
    })

    describe('cadence pin', () => {
        const orgUniverse = { id: 'up-node', name: 'org_universe' }
        const dailyRevenue = { id: 'down-node', name: 'daily_revenue' }
        const TIERED_BOUNDS = {
            frequency_mode: 'tiered',
            options: [
                { cadence: '6hour', allowed: true, blocked_by: null, blocker: null, speeds_up: [orgUniverse] },
                { cadence: '24hour', allowed: false, blocked_by: 'consumer', blocker: dailyRevenue, speeds_up: [] },
            ],
            floor: null,
            ceiling: { label: '6 hours', blocker: dailyRevenue, pinned: false },
            best_effort_sources: [],
            best_effort_sources_withheld: false,
        }
        let nodePatches: { id: string; body: Record<string, unknown> }[]
        let savedQueryPatches: number

        function pinMocks({
            pinned,
            patchStatus = 200,
            nodeOptions = [{ cadence: '24hour', delays_if_pinned: [dailyRevenue], unpinned_cadence: '6hour' }],
        }: {
            pinned: boolean
            patchStatus?: number
            nodeOptions?: Record<string, unknown>[]
        }): Parameters<typeof useMocks>[0] {
            const mocks = apiMocks({ isMaterialized: true, savedQueryExtras: { sync_frequency_bounds: TIERED_BOUNDS } })
            mocks.get!['/api/projects/:team_id/data_modeling_nodes/:id/'] = (req) =>
                new URL(req.request.url).searchParams.get('lookup') === 'saved_query'
                    ? [200, { id: 'node-1' }]
                    : [404, { detail: 'Not found' }]
            mocks.get!['/api/projects/:team_id/data_modeling_nodes/:id/frequency_bounds/'] = [
                200,
                { pinned, options: nodeOptions },
            ]
            mocks.patch = {
                '/api/projects/:team_id/data_modeling_nodes/:id/': async ({ request, params }) => {
                    nodePatches.push({ id: String(params.id), body: (await request.json()) as Record<string, unknown> })
                    return patchStatus === 200
                        ? [200, { id: params.id }]
                        : [patchStatus, { detail: 'Pick how often this view refreshes before pinning it.' }]
                },
                '/api/environments/:team_id/warehouse_saved_queries/:id/': () => {
                    savedQueryPatches += 1
                    return [200, { id: 'view-1' }]
                },
            }
            return mocks
        }

        beforeEach(() => {
            nodePatches = []
            savedQueryPatches = 0
            savedSyncFrequency = '6hour'
        })

        it.each([
            [
                'pins a cadence slower than a downstream view needs',
                false,
                '24hour',
                null,
                { sync_frequency: '24hour', pinned: true },
            ],
            ['unpins and keeps the saved cadence', true, null, false, { pinned: false }],
        ])('%s in one node write', async (_case, pinned, cadence, pinDraft, expectedBody) => {
            useMocks(pinMocks({ pinned }))
            logic = materializationJobsLogic({ viewId: 'view-1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadNodeFrequencySuccess'])
            expect(logic.values.nodeFrequency?.bounds.pinned).toBe(pinned)

            if (cadence) {
                logic.actions.setSyncFrequencyDraft(cadence as SyncFrequencyValue)
            }
            if (pinDraft !== null) {
                logic.actions.setPinDraft(pinDraft)
            }
            expect(logic.values.hasMaterializationChanges).toBe(true)

            await expectLogic(logic, () => logic.actions.saveMaterializationChanges()).toDispatchActions([
                'finishSavingMaterialization',
            ])
            expect(nodePatches).toEqual([{ id: 'node-1', body: expectedBody }])
            expect(savedQueryPatches).toBe(0)
            expect(logic.values.hasMaterializationChanges).toBe(false)
        })

        it('drops a pending pin when the draft moves back to a cadence downstream views allow', async () => {
            useMocks(pinMocks({ pinned: false }))
            logic = materializationJobsLogic({ viewId: 'view-1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadNodeFrequencySuccess'])

            logic.actions.setSyncFrequencyDraft('24hour')
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.pinDraft).toBe(true)
            logic.actions.setSyncFrequencyDraft('6hour')
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.pinDraft).toBeNull()
            expect(logic.values.hasMaterializationChanges).toBe(false)
        })

        it('pins again when a slower cadence is picked after unpinning', async () => {
            savedSyncFrequency = '24hour'
            useMocks(
                pinMocks({
                    pinned: true,
                    nodeOptions: [
                        { cadence: '12hour', delays_if_pinned: [dailyRevenue], unpinned_cadence: '6hour' },
                        { cadence: '24hour', delays_if_pinned: [dailyRevenue], unpinned_cadence: '6hour' },
                    ],
                })
            )
            logic = materializationJobsLogic({ viewId: 'view-1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadNodeFrequencySuccess'])

            logic.actions.setPinDraft(false)
            expect(logic.values.cadencePin?.pinned).toBe(false)
            logic.actions.setSyncFrequencyDraft('12hour')
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.pinDraft).toBe(true)
            expect(logic.values.cadencePin?.pinned).toBe(true)
        })

        it('addresses the node API by the active environment, not the project', async () => {
            ApiConfig.setCurrentProjectId(111)
            ApiConfig.setCurrentTeamId(222)
            const mocks = pinMocks({ pinned: false })
            const requested: string[] = []
            for (const path of [
                '/api/projects/:team_id/data_modeling_nodes/:id/',
                '/api/projects/:team_id/data_modeling_nodes/:id/frequency_bounds/',
            ]) {
                const handler = mocks.get![path]
                mocks.get![path] = (req: any) => {
                    requested.push(String(req.params.team_id))
                    return typeof handler === 'function' ? handler(req) : handler
                }
            }
            useMocks(mocks)
            logic = materializationJobsLogic({ viewId: 'view-1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadNodeFrequencySuccess'])
            expect(requested).toEqual(['222', '222'])
        })

        it('keeps a poll that started before the save from overwriting the saved cadence', async () => {
            useMocks(pinMocks({ pinned: false }))
            logic = materializationJobsLogic({ viewId: 'view-1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess', 'loadNodeFrequencySuccess'])
            const previous = logic.values.savedQuery!
            let resolveStale!: (value: typeof previous) => void
            const stale = new Promise<typeof previous>((resolve) => {
                resolveStale = resolve
            })
            const fetch = jest
                .spyOn(api.dataWarehouseSavedQueries, 'get')
                .mockImplementationOnce(() => stale)
                .mockResolvedValue({ ...previous, sync_frequency: '24hour' })
            try {
                logic.actions.loadSavedQuery()
                logic.actions.setSyncFrequencyDraft('24hour')
                await expectLogic(logic, () => logic.actions.saveMaterializationChanges()).toDispatchActions([
                    'finishSavingMaterialization',
                ])
                resolveStale(previous)
                await expectLogic(logic).toFinishAllListeners()
                expect(logic.values.savedQuery?.sync_frequency).toBe('24hour')
            } finally {
                fetch.mockRestore()
            }
        })
    })
    it.each(['Running', 'Completed'])(
        'polls a %s job at the appropriate interval and recovers from failure',
        async (status) => {
            jest.useFakeTimers()
            let jobsCalls = 0
            let fail = false
            const mocks = apiMocks({ isMaterialized: true })
            mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = (req) => {
                // Only the unfiltered history request is on the polling schedule.
                if (new URL(req.request.url).searchParams.get('status')) {
                    return [200, { results: [], count: 0 }]
                }
                jobsCalls += 1
                return fail ? [500, { detail: 'Unavailable' }] : [200, { results: [{ id: 'job-1', status }], count: 1 }]
            }
            useMocks(mocks)
            logic = materializationJobsLogic({ viewId: 'view-1' })
            logic.mount()
            await jest.advanceTimersByTimeAsync(0)
            const interval = status === 'Running' ? 5000 : 60000
            await jest.advanceTimersByTimeAsync(interval - 1)
            expect(jobsCalls).toBe(1)
            fail = true
            await jest.advanceTimersByTimeAsync(1)
            expect(logic.values.dataModelingJobsError).toBe(true)
            expect(logic.values.dataModelingJobs?.results[0].status).toBe(status)
            await jest.advanceTimersByTimeAsync(59999)
            expect(jobsCalls).toBe(2)
            fail = false
            await jest.advanceTimersByTimeAsync(1)
            expect(logic.values.dataModelingJobsError).toBe(false)
            expect(jobsCalls).toBe(3)
            logic.unmount()
            jest.advanceTimersByTime(60000)
            expect(jobsCalls).toBe(3)
        }
    )

    it('keeps post-action controls blocked through a failed reload and ignores another view', async () => {
        let fail = false
        let materialized = true
        const mocks = apiMocks({ isMaterialized: true })
        mocks.get!['/api/environments/:team_id/warehouse_saved_queries/:id/'] = () =>
            fail ? [500, { detail: 'Unavailable' }] : [200, { id: 'view-1', is_materialized: materialized }]
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic)
            .toDispatchActions(['loadSavedQuerySuccess', 'loadDataModelingJobsSuccess'])
            .toFinishAllListeners()
        dataWarehouseViewsLogic.actions.materializationChanged('other-view')
        expect(logic.values.materializationRefreshPending).toBe(false)
        fail = true
        await expectLogic(logic, () =>
            dataWarehouseViewsLogic.actions.materializationChanged('view-1')
        ).toDispatchActions(['loadSavedQueryFailure', 'loadDataModelingJobsSuccess'])
        expect(logic.values.materializationRefreshPending).toBe(true)
        expect(logic.values.savedQueryError).toBe(true)
        render(createElement(MaterializationRunActions, { viewId: 'view-1' }))
        await expectLogic(logic).toFinishAllListeners()
        expect(screen.getByLabelText('Retry status refresh')).toBeTruthy()
        materialized = false
        fail = false
        await expectLogic(logic, () => {
            fireEvent.click(screen.getByLabelText('Retry status refresh'))
        }).toDispatchActions(['loadSavedQuerySuccess', 'loadDataModelingJobsSuccess'])
        expect(logic.values.materializationRefreshPending).toBe(false)
        expect(logic.values.savedQuery?.is_materialized).toBe(false)
        expect(logic.values.savedQueryError).toBe(false)
    })
    it('keeps a started run pending until its job appears or the wait times out, and reloads on tab return', async () => {
        jest.useFakeTimers()
        let jobs = [{ id: 'run-1', status: 'Completed' }]
        let jobsCalls = 0
        const mocks = apiMocks({ isMaterialized: true })
        mocks.get!['/api/projects/:team_id/data_modeling_jobs/'] = () => {
            jobsCalls += 1
            return [200, { count: jobs.length, results: jobs }]
        }
        useMocks(mocks)
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await jest.advanceTimersByTimeAsync(0)

        logic.actions.setStartingMaterialization(true)
        dataWarehouseViewsLogic.actions.runDataWarehouseSavedQueryFailure('other-view')
        logic.actions.loadDataModelingJobs()
        await jest.advanceTimersByTimeAsync(0)
        expect(logic.values.startingMaterialization).toBe(true)

        jobs = [{ id: 'run-2', status: 'Running' }, ...jobs]
        await jest.advanceTimersByTimeAsync(5000)
        expect(logic.values.startingMaterialization).toBe(false)

        jobs = [
            { id: 'run-2', status: 'Completed' },
            { id: 'run-1', status: 'Completed' },
        ]
        setDocumentHidden(true)
        await jest.advanceTimersByTimeAsync(60000)
        const callsWhileHidden = jobsCalls
        setDocumentHidden(false)
        await jest.advanceTimersByTimeAsync(0)
        expect(jobsCalls).toBe(callsWhileHidden + 1)
        expect(logic.values.dataModelingJobs?.results[0].status).toBe('Completed')

        logic.actions.setStartingMaterialization(true)
        await jest.advanceTimersByTimeAsync(119999)
        expect(logic.values.startingMaterialization).toBe(true)
        await jest.advanceTimersByTimeAsync(1)
        expect(logic.values.startingMaterialization).toBe(false)
    })

    it('ignores a saved query response started before a materialization action', async () => {
        useMocks(apiMocks({ isMaterialized: true }))
        logic = materializationJobsLogic({ viewId: 'view-1' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSavedQuerySuccess']).toFinishAllListeners()
        const previous = logic.values.savedQuery!
        let resolvePrevious!: (value: typeof previous) => void
        const pending = new Promise<typeof previous>((resolve) => {
            resolvePrevious = resolve
        })
        const fetch = jest
            .spyOn(api.dataWarehouseSavedQueries, 'get')
            .mockImplementationOnce(() => pending)
            .mockResolvedValue({ ...previous, is_materialized: false })
        try {
            logic.actions.loadSavedQuery()
            await expectLogic(logic, () =>
                dataWarehouseViewsLogic.actions.materializationChanged('view-1')
            ).toDispatchActions(['loadSavedQuerySuccess', 'loadDataModelingJobsSuccess'])
            resolvePrevious(previous)
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.savedQuery?.is_materialized).toBe(false)
            expect(logic.values.materializationRefreshPending).toBe(false)
        } finally {
            fetch.mockRestore()
        }
    })
})
