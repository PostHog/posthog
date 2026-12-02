import { router } from 'kea-router'
import posthog from 'posthog-js'

import api, { ApiConfig, ApiError } from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'
import { SidePanelTab } from '~/types'

import { suiteRunResultsLogic } from 'products/data_quality/frontend/suiteRunResultsLogic'

import { dataCatalogAgentSyncLogic } from './dataCatalogAgentSyncLogic'
import {
    dataCatalogMetricSceneLogic,
    LINEAGE_RETRY_MS,
    MARKDOWN_DEFINITION_TEMPLATE,
    METRIC_TAB_VIEWED_EVENT,
    MetricSceneTab,
    referencedTablePreviewQuery,
} from './dataCatalogMetricSceneLogic'
import {
    dataCatalogMetricsApproveCreate,
    dataCatalogMetricsPartialUpdate,
    dataCatalogMetricsRetrieve,
    dataCatalogMetricsRunCreate,
} from './generated/api'
import type { DataCatalogMetricApi, DataCatalogMetricRunApi } from './generated/api.schemas'

jest.mock('lib/api', () => {
    class ApiError extends Error {
        status?: number
        detail: string | null
        constructor(message?: string, status?: number, _headers?: unknown, data?: { detail?: string }) {
            super(message)
            this.status = status
            this.detail = data?.detail ?? null
        }
    }
    return {
        __esModule: true,
        default: { dataModelingNodes: { lineage: jest.fn() } },
        ApiConfig: { getCurrentTeamId: jest.fn(() => 1) },
        ApiError,
    }
})

jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({
    lemonToast: { success: jest.fn(), error: jest.fn(), info: jest.fn(), warning: jest.fn() },
}))

jest.mock('./generated/api', () => ({
    dataCatalogMetricsRetrieve: jest.fn(),
    dataCatalogMetricsApproveCreate: jest.fn(),
    dataCatalogMetricsRefreshFromInsightCreate: jest.fn(),
    dataCatalogMetricsPartialUpdate: jest.fn(),
    dataCatalogMetricsDestroy: jest.fn(),
    dataCatalogMetricsRunCreate: jest.fn(),
}))

const SAVED_AT = '2026-10-23T12:00:00.000000Z'
const EDITED_DEFINITION = { kind: 'HogQLQuery', query: 'SELECT 2' }

function buildMetric(overrides: Partial<DataCatalogMetricApi> = {}): DataCatalogMetricApi {
    return {
        id: 'metric-1',
        name: 'weekly_active_users',
        description: 'Weekly active users',
        definition_kind: 'HogQLQuery',
        definition: { kind: 'HogQLQuery', query: 'SELECT 1' },
        status: 'approved',
        is_drifted: false,
        owner: null,
        ...overrides,
    } as DataCatalogMetricApi
}

describe('dataCatalogMetricSceneLogic', () => {
    let logic: ReturnType<typeof dataCatalogMetricSceneLogic.build>

    beforeEach(async () => {
        jest.clearAllMocks()
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(buildMetric())
        initKeaTests()
        logic = dataCatalogMetricSceneLogic({ name: 'weekly_active_users' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadMetricSuccess'])
    })

    afterEach(() => {
        ;(ApiConfig.getCurrentTeamId as jest.Mock).mockReturnValue(1)
    })

    const lineageRequest = (): jest.Mock => api.dataModelingNodes.lineage as unknown as jest.Mock

    it('loads lineage when the tab opens and keeps what it returned', async () => {
        lineageRequest().mockResolvedValue({ nodes: [{ id: 'node-1' }], edges: [] })

        logic.actions.setActiveTab('lineage')
        await expectLogic(logic).toFinishAllListeners()

        expect(lineageRequest()).toHaveBeenCalledWith({ metricId: 'metric-1' })
        expect(logic.values.lineage?.nodes).toHaveLength(1)
        expect(logic.values.lineageProblem).toBeNull()
    })

    it.each([
        ['replaced locally', (metric: DataCatalogMetricApi) => logic.actions.setMetric(metric)],
        [
            'reloaded from the API',
            (metric: DataCatalogMetricApi) => {
                ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(metric)
                logic.actions.loadMetric()
            },
        ],
    ])('reloads lineage when the metric is %s under the open tab', async (_, changeMetric) => {
        lineageRequest().mockResolvedValue({ nodes: [{ id: 'node-1' }], edges: [] })
        logic.actions.setActiveTab('lineage')
        await expectLogic(logic).toFinishAllListeners()
        lineageRequest().mockClear()

        changeMetric(buildMetric({ definition: { kind: 'HogQLQuery', query: 'SELECT 2' } }))
        await expectLogic(logic).toFinishAllListeners()

        expect(lineageRequest()).toHaveBeenCalledTimes(1)
    })

    it('reloads lineage when the metric reloaded while the tab was closed', async () => {
        lineageRequest().mockResolvedValue({ nodes: [{ id: 'node-1' }], edges: [] })
        logic.actions.setActiveTab('lineage')
        await expectLogic(logic).toFinishAllListeners()
        lineageRequest().mockClear()

        logic.actions.setActiveTab('definition')
        logic.actions.loadMetric()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setActiveTab('lineage')
        await expectLogic(logic).toFinishAllListeners()

        expect(lineageRequest()).toHaveBeenCalledTimes(1)
    })

    it('asks for lineage once when the tab opens and the metric reloads together', async () => {
        lineageRequest().mockResolvedValue({ nodes: [], edges: [] })

        logic.actions.setActiveTab('lineage')
        logic.actions.loadMetric()
        await expectLogic(logic).toFinishAllListeners()

        expect(lineageRequest()).toHaveBeenCalledTimes(1)
    })

    it('asks for no lineage for a metric that cannot have one', async () => {
        const markdownMetric = buildMetric({ definition_kind: 'MarkdownDefinition' })
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(markdownMetric)
        logic.actions.setMetric(markdownMetric)
        await expectLogic(logic).toFinishAllListeners()
        lineageRequest().mockClear()

        logic.actions.setActiveTab('lineage')
        await expectLogic(logic).toFinishAllListeners()

        expect(lineageRequest()).not.toHaveBeenCalled()
    })

    it('retries a not-ready lineage exactly once, then reports it missing', async () => {
        jest.useFakeTimers({ doNotFake: ['queueMicrotask', 'nextTick'] })
        try {
            lineageRequest().mockRejectedValue(new ApiError('nope', 404))
            logic.actions.setActiveTab('lineage')
            await jest.advanceTimersByTimeAsync(0)
            expect(lineageRequest()).toHaveBeenCalledTimes(1)

            expect(logic.values.lineageProblem).toBe('not_ready')

            await jest.advanceTimersByTimeAsync(LINEAGE_RETRY_MS)
            expect(lineageRequest()).toHaveBeenCalledTimes(2)

            await jest.advanceTimersByTimeAsync(LINEAGE_RETRY_MS * 3)
            expect(lineageRequest()).toHaveBeenCalledTimes(2)
            expect(logic.values.lineageProblem).toBe('missing')
        } finally {
            jest.useRealTimers()
        }
    })

    it('reloads lineage when the metric is replaced while the request is in flight', async () => {
        let finishFirstRequest: (lineage: unknown) => void = () => {}
        lineageRequest().mockReturnValueOnce(
            new Promise((resolve) => {
                finishFirstRequest = resolve
            })
        )
        lineageRequest().mockResolvedValue({ nodes: [{ id: 'node-2' }], edges: [] })

        logic.actions.setActiveTab('lineage')
        await expectLogic(logic).toDispatchActions(['loadLineage'])
        expect(lineageRequest()).toHaveBeenCalledTimes(1)

        logic.actions.setMetric(buildMetric({ definition: { kind: 'HogQLQuery', query: 'SELECT 2' } }))
        finishFirstRequest({ nodes: [{ id: 'node-1' }], edges: [] })
        await expectLogic(logic).toFinishAllListeners()

        expect(lineageRequest()).toHaveBeenCalledTimes(2)
        expect(logic.values.lineage?.nodes.map((node) => node.id)).toEqual(['node-2'])
    })

    it('keeps the delayed retry when the metric reload lands after the failure', async () => {
        jest.useFakeTimers({ doNotFake: ['queueMicrotask', 'nextTick'] })
        try {
            lineageRequest().mockRejectedValue(new ApiError('nope', 404))
            let finishReload: (metric: DataCatalogMetricApi) => void = () => {}
            ;(dataCatalogMetricsRetrieve as jest.Mock).mockReturnValue(
                new Promise<DataCatalogMetricApi>((resolve) => {
                    finishReload = resolve
                })
            )

            logic.actions.setActiveTab('lineage')
            await jest.advanceTimersByTimeAsync(0)
            expect(logic.values.lineageProblem).toBe('not_ready')

            finishReload(buildMetric())
            await jest.advanceTimersByTimeAsync(0)
            expect(lineageRequest()).toHaveBeenCalledTimes(1)

            await jest.advanceTimersByTimeAsync(LINEAGE_RETRY_MS)
            expect(lineageRequest()).toHaveBeenCalledTimes(2)
        } finally {
            jest.useRealTimers()
        }
    })

    it('drops the delayed retry when a refresh loaded lineage inside the window', async () => {
        jest.useFakeTimers({ doNotFake: ['queueMicrotask', 'nextTick'] })
        try {
            lineageRequest().mockRejectedValue(new ApiError('nope', 404))
            logic.actions.setActiveTab('lineage')
            await jest.advanceTimersByTimeAsync(0)
            expect(logic.values.lineageProblem).toBe('not_ready')
            lineageRequest().mockClear()

            lineageRequest().mockResolvedValueOnce({ nodes: [{ id: 'node-1' }], edges: [] })
            lineageRequest().mockRejectedValue(new ApiError('boom', 500))
            logic.actions.loadLineage()
            await jest.advanceTimersByTimeAsync(0)
            expect(logic.values.lineage?.nodes).toHaveLength(1)

            await jest.advanceTimersByTimeAsync(LINEAGE_RETRY_MS * 2)
            expect(lineageRequest()).toHaveBeenCalledTimes(1)
            expect(logic.values.lineageProblem).toBeNull()
        } finally {
            jest.useRealTimers()
        }
    })

    it.each([
        [404, 'not_ready'],
        [403, 'no_warehouse_access'],
        [500, 'failed'],
    ])('turns a %s into the %s screen', async (status, expected) => {
        lineageRequest().mockRejectedValue(new ApiError('nope', status))

        logic.actions.setActiveTab('lineage')
        await expectLogic(logic).toDispatchActions(['loadLineageFailure'])

        expect(logic.values.lineageProblem).toBe(expected)
        expect(logic.values.lineageRetried).toBe(expected === 'not_ready')
    })

    it.each([
        [404, false],
        [500, true],
    ])('reports a %s from loading the metric only when it is unexpected', async (status, reported) => {
        const captureException = jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as any)
        const loadError = new ApiError('Not found.', status)
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockRejectedValue(loadError)
        const missingMetricLogic = dataCatalogMetricSceneLogic({ name: 'no_such_metric' })
        try {
            await expectLogic(missingMetricLogic, () => {
                missingMetricLogic.mount()
            }).toDispatchActions(['loadMetricFailure'])

            expect(captureException.mock.calls.some(([error]) => error === loadError)).toBe(reported)
        } finally {
            missingMetricLogic.unmount()
            captureException.mockRestore()
        }
    })

    it.each([
        ['opens the data quality tab for its own metric', 'metric-1', 'data-quality'],
        ['stays put for another metric', 'metric-2', 'definition'],
    ])('when a toast asks to show run results, %s', (_, subjectId, expectedTab) => {
        suiteRunResultsLogic.actions.revealSubjectResults({ subjectType: 'metric', subjectId })

        expect(logic.values.activeTab).toBe(expectedTab)
    })

    it('redirects the legacy tests key to the data quality tab and preserves it on rename', async () => {
        router.actions.push(urls.dataCatalogMetric('weekly_active_users'), { tab: 'tests' })
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.activeTab).toBe('data-quality')
        expect(router.values.searchParams.tab).toBe('data-quality')
        expect(logic.values.mountedTabs).toEqual(['data-quality'])
        logic.actions.setActiveTab('definition')
        expect(router.values.searchParams.tab).toBeUndefined()
        expect(logic.values.mountedTabs).toEqual(['data-quality', 'definition'])
        logic.actions.setActiveTab('data-quality')
        expect(router.values.searchParams.tab).toBe('data-quality')
        ;(dataCatalogMetricsPartialUpdate as jest.Mock).mockResolvedValue(buildMetric({ name: 'wau' }))
        logic.actions.renameMetric('wau')
        await expectLogic(logic).toFinishAllListeners()
        expect(router.values.searchParams.tab).toBe('data-quality')
    })

    it.each([
        ['on', [true], false, 'usage'],
        ['off', [false], false, 'definition'],
        ['on after the page loads', [false, true], false, 'usage'],
        ['on in the Quill layout', [true], true, 'definition'],
    ])(
        'opens the usage tab from a link only when its flag is on (flag %s)',
        async (_, flagStates: boolean[], quillLayout: boolean, expectedTab) => {
            const setUsageFlag = (flagOn: boolean): void => {
                featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.DATA_CATALOG_USAGE], {
                    [FEATURE_FLAGS.DATA_CATALOG_USAGE]: flagOn,
                    [FEATURE_FLAGS.TODAY_RAIL_NAV]: quillLayout,
                    [FEATURE_FLAGS.DATA_CATALOG_RESTRUCTURE]: quillLayout,
                })
            }
            const [flagAtLoad, ...laterFlags] = flagStates
            setUsageFlag(flagAtLoad)
            router.actions.push(urls.dataCatalogMetric('weekly_active_users'), { tab: 'usage' })
            await expectLogic(logic).toFinishAllListeners()
            laterFlags.forEach(setUsageFlag)
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.activeTab).toBe(expectedTab)
        }
    )

    const RESTRUCTURE = [FEATURE_FLAGS.TODAY_RAIL_NAV, FEATURE_FLAGS.DATA_CATALOG_RESTRUCTURE]

    it.each([
        [
            'a landing on the default tab, then tab clicks',
            [],
            undefined,
            ['lineage', 'definition'],
            null,
            [
                ['definition', 'classic'],
                ['lineage', 'classic'],
                ['definition', 'classic'],
            ],
        ],
        ['a tab link', RESTRUCTURE, 'lineage', [], null, [['lineage', 'restructured']]],
        ['flags that arrive after the URL', null, 'data-quality', [], RESTRUCTURE, [['data-quality', 'restructured']]],
    ])(
        'reports each metric tab view once, with its layout (%s)',
        async (_, flagsBefore, tabParam, clicks, flagsAfter, expected) => {
            lineageRequest().mockResolvedValue({ nodes: [], edges: [] })
            const capture = jest.spyOn(posthog, 'capture').mockImplementation()
            const setFlags = (flags: string[]): void =>
                featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
            if (flagsBefore) {
                setFlags(flagsBefore)
            }
            router.actions.push(urls.dataCatalogMetric('weekly_active_users'), tabParam ? { tab: tabParam } : {})
            await expectLogic(logic).toFinishAllListeners()
            for (const tab of clicks as MetricSceneTab[]) {
                logic.actions.setActiveTab(tab)
                await expectLogic(logic).toFinishAllListeners()
            }
            if (flagsAfter) {
                setFlags(flagsAfter)
            }
            await expectLogic(logic).toFinishAllListeners()

            const views = capture.mock.calls
                .filter(([event]) => event === METRIC_TAB_VIEWED_EVENT)
                .map(([, properties]) => [properties?.tab, properties?.layout])
            expect(views).toEqual(expected)
        }
    )

    it.each(['HogQLQuery', 'TrendsQuery', 'FunnelsQuery', 'EventsNode', 'MarkdownDefinition', null])(
        'allows check authoring only for a HogQL definition (%s)',
        (definition_kind) => {
            logic.actions.setMetric(buildMetric({ definition_kind }))
            expect(logic.values.supportsMetricChecks).toBe(definition_kind === 'HogQLQuery')
        }
    )

    it.each([
        ['Save and reset to proposed', false, 'proposed', 0],
        ['Save and approve', true, 'approved', 1],
    ])('%s on an approved metric edit', async (_button, approve, expectedStatus, approveCalls) => {
        ;(dataCatalogMetricsPartialUpdate as jest.Mock).mockResolvedValue(
            buildMetric({ status: 'proposed', definition: EDITED_DEFINITION, updated_at: SAVED_AT })
        )
        ;(dataCatalogMetricsApproveCreate as jest.Mock).mockResolvedValue(
            buildMetric({ status: 'approved', definition: EDITED_DEFINITION })
        )

        logic.actions.updateMetric({ definition: EDITED_DEFINITION }, approve)
        await expectLogic(logic).toFinishAllListeners()

        expect((dataCatalogMetricsApproveCreate as jest.Mock).mock.calls).toEqual(
            Array(approveCalls).fill(['1', 'weekly_active_users', { expected_updated_at: SAVED_AT }])
        )
        expect(logic.values.metric?.status).toEqual(expectedStatus)
    })

    it('keeps a saved edit proposed when approving it fails', async () => {
        ;(dataCatalogMetricsPartialUpdate as jest.Mock).mockResolvedValue(
            buildMetric({ status: 'proposed', definition: EDITED_DEFINITION, updated_at: SAVED_AT })
        )
        ;(dataCatalogMetricsApproveCreate as jest.Mock).mockRejectedValue(new ApiError('changed', 409))

        logic.actions.updateMetric({ definition: EDITED_DEFINITION }, true)
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.metric).toMatchObject({ status: 'proposed', definition: EDITED_DEFINITION })
        expect(lemonToast.warning).toHaveBeenCalledWith(
            'Metric saved, but approving it failed. Approve it from the banner.'
        )
        expect(logic.values.mutating).toBe(false)
    })

    it('never approves when saving fails', async () => {
        ;(dataCatalogMetricsPartialUpdate as jest.Mock).mockRejectedValue(new ApiError('nope', 500))

        logic.actions.updateMetric({ definition: EDITED_DEFINITION }, true)
        await expectLogic(logic).toFinishAllListeners()

        expect(dataCatalogMetricsApproveCreate).not.toHaveBeenCalled()
        expect(logic.values.metric?.status).toEqual('approved')
        expect(logic.values.mutating).toBe(false)
    })

    it.each([
        ['events', 'SELECT * FROM events LIMIT 100'],
        ['sales-data', 'SELECT * FROM "sales-data" LIMIT 100'],
        ['postgres.orders', 'SELECT * FROM postgres.orders LIMIT 100'],
    ])('previews the referenced table %s with an escaped name', (tableName, expected) => {
        expect(referencedTablePreviewQuery(tableName)).toEqual(expected)
    })

    it('confirms an approval by the metric display name', async () => {
        ;(dataCatalogMetricsApproveCreate as jest.Mock).mockResolvedValue(
            buildMetric({ status: 'approved', display_name: 'Weekly active users' })
        )

        logic.actions.approveMetric()
        await expectLogic(logic).toFinishAllListeners()

        expect(lemonToast.success).toHaveBeenCalledWith('Approved Weekly active users')
    })

    it('surfaces refresh when approve returns 409 and leaves the metric untouched', async () => {
        ;(dataCatalogMetricsApproveCreate as jest.Mock).mockRejectedValue(new ApiError('drifted', 409))

        logic.actions.approveMetric()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.metric?.status).toEqual('approved')
        const errorCall = (lemonToast.error as jest.Mock).mock.calls.at(-1)
        expect(errorCall?.[1]?.button?.label).toEqual('Refresh from insight')
    })

    it('stores the run result envelope', async () => {
        const envelope: Partial<DataCatalogMetricRunApi> = {
            status: 'approved',
            results: [{ value: 5 }],
            instructions: null,
            compiled_query: 'SELECT count()',
            posthog_url: 'https://us.posthog.com/project/1/sql',
        }
        ;(dataCatalogMetricsRunCreate as jest.Mock).mockResolvedValue(envelope)

        logic.actions.loadRunResult()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.runResult?.compiled_query).toEqual('SELECT count()')
    })

    it('records the run and opens the agent when running with AI without scene integration', async () => {
        ;(dataCatalogMetricsRunCreate as jest.Mock).mockResolvedValue({ results: [] })

        logic.actions.runMetricWithAI()
        await expectLogic(logic).toFinishAllListeners()

        expect(dataCatalogMetricsRunCreate).toHaveBeenCalledWith('1', 'weekly_active_users', {})
        expect(sidePanelStateLogic.values.selectedTab).toEqual(SidePanelTab.Max)
        expect(aiPromptLogic.values.pendingPrompts.sidepanel?.prompt).toContain('weekly_active_users')
    })

    it.each([
        [false, ['Data catalog', 'Weekly active users']],
        [true, ['Data catalog', 'Metrics', 'Weekly active users']],
    ])('with the catalog restructure %s the breadcrumbs read %j', (restructure, names) => {
        logic.actions.setMetric(buildMetric({ display_name: 'Weekly active users' }))
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: restructure,
            [FEATURE_FLAGS.DATA_CATALOG_RESTRUCTURE]: restructure,
        })

        expect(logic.values.breadcrumbs.map((crumb) => crumb.name)).toEqual(names)
    })

    it('discards the edited draft when the definition editor closes without saving', async () => {
        jest.clearAllMocks()
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(
            buildMetric({
                name: 'markdown_metric',
                definition_kind: 'MarkdownDefinition',
                definition: { kind: 'MarkdownDefinition', markdown: '1. Count the users' },
            })
        )
        const markdownLogic = dataCatalogMetricSceneLogic({ name: 'markdown_metric' })
        markdownLogic.mount()
        await expectLogic(markdownLogic).toDispatchActions(['loadMetricSuccess'])

        markdownLogic.actions.setEditingDefinition(true)
        markdownLogic.actions.setDraftMarkdown('edited but abandoned')
        markdownLogic.actions.setEditingDefinition(false)
        await expectLogic(markdownLogic).toFinishAllListeners()

        expect(markdownLogic.values.draftMarkdown).toEqual('1. Count the users')
        markdownLogic.unmount()
    })

    it('keeps the in-progress draft when the metric reloads while the editor is open', async () => {
        jest.clearAllMocks()
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(
            buildMetric({
                name: 'markdown_metric',
                definition_kind: 'MarkdownDefinition',
                definition: { kind: 'MarkdownDefinition', markdown: '1. Count the users' },
            })
        )
        const markdownLogic = dataCatalogMetricSceneLogic({ name: 'markdown_metric' })
        markdownLogic.mount()
        await expectLogic(markdownLogic).toDispatchActions(['loadMetricSuccess'])

        markdownLogic.actions.setEditingDefinition(true)
        markdownLogic.actions.setDraftMarkdown('1. Count the users who paid')
        // A second load lands while the editor is open, e.g. revisiting the route.
        markdownLogic.actions.loadMetric()
        await expectLogic(markdownLogic).toDispatchActions(['loadMetricSuccess']).toFinishAllListeners()

        expect(markdownLogic.values.draftMarkdown).toEqual('1. Count the users who paid')
        markdownLogic.unmount()
    })

    it('starting markdown editing on a stub seeds the template without saving', async () => {
        jest.clearAllMocks()
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(
            buildMetric({ name: 'stub_metric', definition_kind: null, definition: null, status: 'proposed' })
        )
        const stubLogic = dataCatalogMetricSceneLogic({ name: 'stub_metric' })
        stubLogic.mount()
        await expectLogic(stubLogic).toDispatchActions(['loadMetricSuccess'])

        stubLogic.actions.startEditingMarkdown()
        await expectLogic(stubLogic).toFinishAllListeners()

        expect(stubLogic.values.editingDefinition).toBe(true)
        expect(stubLogic.values.draftMarkdown).toEqual(MARKDOWN_DEFINITION_TEMPLATE)
        expect(dataCatalogMetricsPartialUpdate).not.toHaveBeenCalled()
        stubLogic.unmount()
    })

    it('renaming issues the patch against the old name and navigates to the new URL', async () => {
        ;(dataCatalogMetricsPartialUpdate as jest.Mock).mockResolvedValue(buildMetric({ name: 'wau' }))

        logic.actions.renameMetric('wau')
        await expectLogic(logic).toFinishAllListeners()

        expect(dataCatalogMetricsPartialUpdate).toHaveBeenCalledWith('1', 'weekly_active_users', { name: 'wau' })
        expect(router.values.location.pathname).toContain('/wau')
    })

    it('renaming to an invalid name issues no request', async () => {
        logic.actions.renameMetric('has-dash')
        await expectLogic(logic).toFinishAllListeners()

        expect(dataCatalogMetricsPartialUpdate).not.toHaveBeenCalled()
        expect(lemonToast.error).toHaveBeenCalled()
    })

    it('carries an open markdown draft to an externally renamed metric once', async () => {
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(
            buildMetric({
                name: 'daily_paying_users',
                definition_kind: 'MarkdownDefinition',
                definition: { kind: 'MarkdownDefinition', markdown: '1. Count the users' },
            })
        )
        logic.actions.setEditingDefinition(true)
        logic.actions.setDraftMarkdown('1. Count users who paid')
        logic.actions.renamedExternally('daily_paying_users')
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.location.pathname).toContain('/daily_paying_users')

        const renamedLogic = dataCatalogMetricSceneLogic({ name: 'daily_paying_users' })
        renamedLogic.mount()
        await expectLogic(renamedLogic).toDispatchActions(['loadMetricSuccess']).toFinishAllListeners()

        expect(renamedLogic.values.editingDefinition).toBe(true)
        expect(renamedLogic.values.draftMarkdown).toEqual('1. Count users who paid')
        renamedLogic.unmount()

        const reloadedLogic = dataCatalogMetricSceneLogic({ name: 'daily_paying_users' })
        reloadedLogic.mount()
        await expectLogic(reloadedLogic).toDispatchActions(['loadMetricSuccess']).toFinishAllListeners()

        expect(reloadedLogic.values.editingDefinition).toBe(false)
        expect(reloadedLogic.values.draftMarkdown).toEqual('1. Count the users')
        reloadedLogic.unmount()
    })

    it('drops a carried draft when the rename also switched the definition to a query kind', async () => {
        // One agent call can rename the metric and replace its definition. The query-kind view has
        // no markdown editor, so restoring the draft would leave text the user cannot reach.
        logic.actions.setEditingDefinition(true)
        logic.actions.setDraftMarkdown('1. Count users who paid')
        logic.actions.renamedExternally('daily_paying_users')
        await expectLogic(logic).toFinishAllListeners()

        const renamedLogic = dataCatalogMetricSceneLogic({ name: 'daily_paying_users' })
        renamedLogic.mount()
        await expectLogic(renamedLogic).toDispatchActions(['loadMetricSuccess']).toFinishAllListeners()

        expect(renamedLogic.values.editingDefinition).toBe(false)
        expect(renamedLogic.values.draftMarkdown).toEqual('')
        renamedLogic.unmount()
    })

    it('closes the open editor when the definition becomes a query kind', async () => {
        jest.clearAllMocks()
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(
            buildMetric({
                name: 'markdown_metric',
                definition_kind: 'MarkdownDefinition',
                definition: { kind: 'MarkdownDefinition', markdown: '1. Count the users' },
            })
        )
        const markdownLogic = dataCatalogMetricSceneLogic({ name: 'markdown_metric' })
        markdownLogic.mount()
        await expectLogic(markdownLogic).toDispatchActions(['loadMetricSuccess'])

        markdownLogic.actions.setEditingDefinition(true)
        markdownLogic.actions.setDraftMarkdown('1. Count the users who paid')
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(
            buildMetric({ name: 'markdown_metric', definition_kind: 'HogQLQuery' })
        )
        markdownLogic.actions.loadMetric()
        await expectLogic(markdownLogic).toDispatchActions(['loadMetricSuccess']).toFinishAllListeners()

        expect(markdownLogic.values.editingDefinition).toBe(false)
        expect(markdownLogic.values.draftSql).toEqual('SELECT 1')
        markdownLogic.unmount()
    })

    it('does not reopen a carried draft after the load it was handed to fails', async () => {
        logic.actions.setEditingDefinition(true)
        logic.actions.setDraftMarkdown('1. Count users who paid')
        logic.actions.renamedExternally('daily_paying_users')
        await expectLogic(logic).toFinishAllListeners()
        ;(dataCatalogMetricsRetrieve as jest.Mock).mockRejectedValueOnce(new ApiError('gone', 404))

        const failedLogic = dataCatalogMetricSceneLogic({ name: 'daily_paying_users' })
        failedLogic.mount()
        await expectLogic(failedLogic).toDispatchActions(['loadMetricFailure']).toFinishAllListeners()
        failedLogic.unmount()

        ;(dataCatalogMetricsRetrieve as jest.Mock).mockResolvedValue(
            buildMetric({
                name: 'daily_paying_users',
                definition_kind: 'MarkdownDefinition',
                definition: { kind: 'MarkdownDefinition', markdown: '1. Count the users' },
            })
        )
        const revisitedLogic = dataCatalogMetricSceneLogic({ name: 'daily_paying_users' })
        revisitedLogic.mount()
        await expectLogic(revisitedLogic).toDispatchActions(['loadMetricSuccess']).toFinishAllListeners()

        expect(revisitedLogic.values.editingDefinition).toBe(false)
        expect(revisitedLogic.values.draftMarkdown).toEqual('1. Count the users')
        revisitedLogic.unmount()
    })

    it('does not carry a draft when an externally renamed metric is not being edited', async () => {
        logic.actions.renamedExternally('daily_paying_users')
        await expectLogic(logic).toFinishAllListeners()

        const renamedLogic = dataCatalogMetricSceneLogic({ name: 'daily_paying_users' })
        renamedLogic.mount()
        await expectLogic(renamedLogic).toDispatchActions(['loadMetricSuccess']).toFinishAllListeners()

        expect(renamedLogic.values.editingDefinition).toBe(false)
        expect(renamedLogic.values.draftMarkdown).toEqual('')
        renamedLogic.unmount()
    })

    it('does not restore a handed-off draft into a same-named metric in another project', async () => {
        logic.actions.setEditingDefinition(true)
        logic.actions.setDraftMarkdown('1. Count users who paid')
        logic.actions.renamedExternally('cross_project_metric')
        await expectLogic(logic).toFinishAllListeners()

        // The rename target's load in project 1 never consumed the draft (it failed or was
        // interrupted). Opening the same metric name in another project must not restore it.
        ;(ApiConfig.getCurrentTeamId as jest.Mock).mockReturnValue(2)
        const otherProjectLogic = dataCatalogMetricSceneLogic({ name: 'cross_project_metric' })
        otherProjectLogic.mount()
        await expectLogic(otherProjectLogic).toDispatchActions(['loadMetricSuccess']).toFinishAllListeners()

        expect(otherProjectLogic.values.editingDefinition).toBe(false)
        expect(otherProjectLogic.values.draftMarkdown).toEqual('')
        otherProjectLogic.unmount()
    })

    it('keeps the shared open-metric slot when the previous instance unmounts after the rename target mounts', async () => {
        // A rename mounts the new keyed instance before React releases the old one. The old
        // instance's late unmount must not blank the metric the new instance registered.
        const renamedLogic = dataCatalogMetricSceneLogic({ name: 'wau' })
        renamedLogic.mount()
        await expectLogic(renamedLogic).toDispatchActions(['loadMetricSuccess'])

        logic.unmount()

        expect(dataCatalogAgentSyncLogic.values.openMetricName).toEqual('wau')
        renamedLogic.unmount()
    })

    it('issues no requests for a traversal-shaped metric name', async () => {
        // props.name is interpolated unencoded into the request path, so a "../"-shaped route
        // value must never reach retrieve/run/approve/refresh/update/delete.
        jest.clearAllMocks()
        const traversalLogic = dataCatalogMetricSceneLogic({ name: '../../../1/data_catalog/metrics/other' })
        traversalLogic.mount()
        await expectLogic(traversalLogic).toDispatchActions(['loadMetricFailure'])

        traversalLogic.actions.approveMetric()
        traversalLogic.actions.refreshMetricFromInsight()
        traversalLogic.actions.updateMetric({ definition: { kind: 'HogQLQuery', query: 'SELECT 2' } })
        traversalLogic.actions.renameMetric('valid_name')
        traversalLogic.actions.deleteMetric()
        traversalLogic.actions.loadRunResult()
        await expectLogic(traversalLogic).toFinishAllListeners()

        expect(dataCatalogMetricsRetrieve).not.toHaveBeenCalled()
        expect(dataCatalogMetricsRunCreate).not.toHaveBeenCalled()
        expect(dataCatalogMetricsApproveCreate).not.toHaveBeenCalled()
        expect(dataCatalogMetricsPartialUpdate).not.toHaveBeenCalled()

        traversalLogic.unmount()
    })
})
