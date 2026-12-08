import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_TEAM, MOCK_DEFAULT_USER } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic, partial } from 'kea-test-utils'

import { LemonDialog, lemonToast } from '@posthog/lemon-ui'
import * as dashboardsApi from '@posthog/products-dashboards/frontend/generated/api'

import { ApiError } from 'lib/api'
import { tryShowMCPHint } from 'lib/components/MCPHint/mcpHintLogic'
import { OrganizationMembershipLevel } from 'lib/constants'
import {
    MANAGED_TRINO_SCHEMA_SCOPE,
    databaseTableListLogic,
} from 'scenes/data-management/database/databaseTableListLogic'
import { draftsLogic } from 'scenes/data-warehouse/editor/draftsLogic'
import { dataWarehouseViewsLogic } from 'scenes/data-warehouse/saved_queries/dataWarehouseViewsLogic'
import { insightsApi } from 'scenes/insights/utils/api'
import { getMarkdownNotebookMarkdown } from 'scenes/notebooks/Notebook/markdownNotebookV2'
import { NotebookNodeType } from 'scenes/notebooks/types'
import { defaultNotebookContent } from 'scenes/notebooks/utils'
import { organizationLogic } from 'scenes/organizationLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import type { MockSignature } from '~/mocks/utils'
import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { dataVisualizationLogic } from '~/queries/nodes/DataVisualization/dataVisualizationLogic'
import * as queryRunner from '~/queries/query'
import { BIConfig, BIField, BIVisualizationNode } from '~/queries/schema/schema-business-intelligence'
import {
    DataTableNode,
    DataVisualizationNode,
    HogQLFilters,
    HogQLMetadataResponse,
    HogQLQuery,
    NodeKind,
} from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { ChartDisplayType, InsightShortId, InsightModel } from '~/types'

import { BIEditorView, DEFAULT_BI_CONFIG, buildBIQuery } from 'products/business_intelligence/frontend/biEditorTypes'
import { metricsLogic } from 'products/data_catalog/frontend/metricsLogic'
import { connectionSelectorLogic } from 'products/data_warehouse/frontend/shared/logics/connectionSelectorLogic'
import { CONNECTION_SAVE_AS_VIEW_REASON } from 'products/data_warehouse/frontend/shared/viewEngine'
import { sqlEditorDraftStorage } from 'products/data_warehouse/frontend/sqlEditorDraftStorage'

import { buildSqlNotebook, editorSceneLogic } from './editorSceneLogic'
import { OutputTab } from './outputPaneLogic'
import { SELECTION_NOT_A_QUERY } from './saveCandidateProblems'
import {
    activeTabMatchesUrlTarget,
    getDisplayTypeToSaveInsight,
    sqlEditorLogic,
    MANAGED_WAREHOUSE_SOURCE_PREFIX,
} from './sqlEditorLogic'
import { SQLEditorMode } from './sqlEditorModes'

// endpointLogic uses permanentlyMount() with a keyed logic, which crashes in
// tests without the full React component tree — disable auto-mounting
jest.mock('lib/utils/kea-logic-builders', () => ({
    permanentlyMount: () => () => {},
}))

jest.mock('lib/components/MCPHint/mcpHintLogic', () => ({
    ...jest.requireActual('lib/components/MCPHint/mcpHintLogic'),
    tryShowMCPHint: jest.fn(),
}))

const MOCK_INSIGHT_SHORT_ID = 'abc123' as InsightShortId

const MOCK_INSIGHT_QUERY: DataVisualizationNode = {
    kind: NodeKind.DataVisualizationNode,
    source: {
        kind: NodeKind.HogQLQuery,
        query: 'SELECT count() FROM events',
    },
}

const MOCK_DATA_TABLE_INSIGHT_SHORT_ID = 'def456' as InsightShortId

const MOCK_DATA_TABLE_INSIGHT_QUERY: DataTableNode = {
    kind: NodeKind.DataTableNode,
    source: {
        kind: NodeKind.HogQLQuery,
        query: 'SELECT count() FROM persons',
    },
}

const MOCK_DATA_TABLE_INSIGHT: InsightModel = {
    id: 2,
    short_id: MOCK_DATA_TABLE_INSIGHT_SHORT_ID,
    name: 'DataTable Insight',
    query: MOCK_DATA_TABLE_INSIGHT_QUERY,
    result: null,
    dashboard_tiles: [],
    saved: true,
    order: null,
    last_refresh: null,
    created_at: '2024-01-01T00:00:00.000Z',
    created_by: null,
    deleted: false,
    description: '',
    is_sample: false,
    is_shared: null,
    pinned: null,
    refresh_interval: null,
    updated_at: '2024-01-01T00:00:00.000Z',
    updated_by: null,
    visibility: null,
    last_modified_at: '2024-01-01T00:00:00.000Z',
    last_modified_by: null,
    layouts: {},
    color: null,
    user_access_level: 'none',
} as InsightModel

const MOCK_INSIGHT: InsightModel = {
    id: 1,
    short_id: MOCK_INSIGHT_SHORT_ID,
    name: 'Test Insight',
    query: MOCK_INSIGHT_QUERY,
    result: null,
    dashboard_tiles: [],
    saved: true,
    order: null,
    last_refresh: null,
    created_at: '2024-01-01T00:00:00.000Z',
    created_by: null,
    deleted: false,
    description: '',
    is_sample: false,
    is_shared: null,
    pinned: null,
    refresh_interval: null,
    updated_at: '2024-01-01T00:00:00.000Z',
    updated_by: null,
    visibility: null,
    last_modified_at: '2024-01-01T00:00:00.000Z',
    last_modified_by: null,
    layouts: {},
    color: null,
    user_access_level: 'none',
} as InsightModel

const MOCK_VIEW = {
    id: 'test-view',
    name: 'Test view',
    query: {
        kind: NodeKind.HogQLQuery,
        query: 'SELECT 1',
    },
    is_materialized: false,
    latest_history_id: null,
    sync_frequency: null,
    status: null,
    last_run_at: null,
    latest_error: null,
} as any

const MOCK_DRAFT = {
    id: 'test-draft',
    name: 'Test draft',
    query: {
        kind: NodeKind.HogQLQuery,
        query: 'SELECT 2',
    },
    saved_query_id: MOCK_VIEW.id,
} as any

function createMockMonaco(): any {
    const mockModel = {
        getValue: () => '',
        setValue: jest.fn(),
        onDidChangeContent: jest.fn(() => ({ dispose: jest.fn() })),
        dispose: jest.fn(),
    }

    return {
        Uri: {
            parse: (uri: string) => ({ toString: () => uri, path: uri }),
        },
        editor: {
            getModel: () => null,
            createModel: () => mockModel,
        },
    }
}

function createMockEditor(): any {
    return {
        setModel: jest.fn(),
        focus: jest.fn(),
        getModel: () => null,
        getSelection: () => null,
        getPosition: () => null,
        // A live editor has a DOM node; the logic reads this to skip writes to a disposed editor.
        getDomNode: () => document.createElement('div'),
    }
}

// A Monaco model that records pushEditOperations as if it had a real undo stack, so tests can
// assert an edit is applied undoably (pushEditOperations) rather than via model.setValue
// (which would wipe history).
function createUndoTrackingModel(initialValue: string): any {
    let value = initialValue
    return {
        getValue: () => value,
        getFullModelRange: () => ({
            startLineNumber: 1,
            startColumn: 1,
            endLineNumber: 1,
            endColumn: value.length + 1,
        }),
        pushStackElement: jest.fn(),
        pushEditOperations: jest.fn((_before: any, ops: any[]) => {
            value = ops[0].text
            return null
        }),
        setValue: jest.fn((next: string) => {
            value = next
        }),
        onDidChangeContent: jest.fn(() => ({ dispose: jest.fn() })),
        dispose: jest.fn(),
    }
}

function createMonacoWithModel(model: any): any {
    const monaco = createMockMonaco()
    monaco.editor.getModel = () => model
    monaco.editor.createModel = () => model
    return monaco
}

async function runDebouncedAction(action: () => void): Promise<void> {
    jest.useFakeTimers()
    try {
        action()
        await jest.advanceTimersByTimeAsync(600)
    } finally {
        jest.useRealTimers()
    }
}

describe('sqlEditorLogic', () => {
    let logic: ReturnType<typeof sqlEditorLogic.build>
    let editorRootLogic: ReturnType<typeof editorSceneLogic.build> | undefined
    let databaseLogic: ReturnType<typeof databaseTableListLogic.build>
    const TAB_ID = '1'
    let queryEndpointMock: jest.Mock
    let materializeEndpointMock: jest.Mock
    // Lets a test control the server's current activity-log head returned by the saved-query GET.
    let serverViewHistoryId: string | null = null
    let serverViewQuery: string | undefined

    beforeEach(async () => {
        localStorage.clear()
        sessionStorage.clear()
        serverViewHistoryId = null
        serverViewQuery = undefined
        queryEndpointMock = jest.fn(() => [200, { tables: {}, joins: [] }])
        materializeEndpointMock = jest.fn(() => [200, {}])
        useMocks({
            get: {
                '/api/environments/:team_id/insights/': ({ request }) => {
                    const shortId = new URL(request.url).searchParams.get('short_id')
                    if (shortId === MOCK_INSIGHT_SHORT_ID) {
                        return [200, { results: [MOCK_INSIGHT] }]
                    }
                    if (shortId === MOCK_DATA_TABLE_INSIGHT_SHORT_ID) {
                        return [200, { results: [MOCK_DATA_TABLE_INSIGHT] }]
                    }
                    return [200, { results: [] }]
                },
                '/api/projects/:team_id/warehouse_saved_queries/': { results: [MOCK_VIEW] },
                '/api/:scope/:team_id/warehouse_saved_queries/:id/': ({ params }) => {
                    if (params.id === MOCK_VIEW.id) {
                        return [
                            200,
                            {
                                ...MOCK_VIEW,
                                latest_history_id: serverViewHistoryId ?? MOCK_VIEW.latest_history_id,
                                query: { ...MOCK_VIEW.query, query: serverViewQuery ?? MOCK_VIEW.query.query },
                            },
                        ]
                    }
                    return [404]
                },
                '/api/environments/:team_id/data_modeling_nodes/': { results: [] },
                '/api/environments/:team_id/data_modeling_edges/': { results: [] },
                '/api/environments/:team_id/data_modeling_jobs/recent/': [],
                '/api/environments/:team_id/data_modeling_jobs/running/': [],
                '/api/environments/:team_id/data_modeling_nodes/lineage/': { nodes: [], edges: [] },
                '/api/projects/:team_id/external_data_sources/connections/': [],
                '/api/user_home_settings/@me/': {},
            },
            post: {
                '/api/environments/:team_id/query/': queryEndpointMock,
                '/api/environments/:team_id/warehouse_saved_queries/check_incremental/': {
                    eligible: false,
                    key_candidates: [],
                    unique_key_candidates: [],
                    key_candidate_types: {},
                    blockers: [],
                    warnings: [],
                },
                '/api/environments/:team_id/warehouse_saved_queries/': () => [
                    200,
                    {
                        id: 'created-view-id',
                        columns: [],
                        name: 'Materialized view',
                        query: { kind: NodeKind.HogQLQuery, query: 'SELECT 1' },
                        is_materialized: false,
                        latest_history_id: null,
                        sync_frequency: null,
                        status: null,
                        last_run_at: null,
                        latest_error: null,
                    },
                ],
                // The generated client requests the projects path; the environments alias is a
                // server-side rewrite that msw does not apply, so a mock on it never matches.
                '/api/projects/:team_id/warehouse_saved_queries/:id/materialize/': materializeEndpointMock,
            },
            patch: {
                '/api/user_home_settings/@me/': [200],
                '/api/environments/:team_id/warehouse_saved_queries/:id/': ({ params }) => [
                    200,
                    { ...MOCK_VIEW, id: params.id, latest_history_id: 'updated-history-id' },
                ],
            },
            delete: {
                '/api/environments/:team_id/query/:id/': [204],
                '/api/environments/:team_id/warehouse_saved_queries/:id/': [204],
            },
        })

        initKeaTests()
        databaseLogic = databaseTableListLogic()
        databaseLogic.mount()
    })

    afterEach(() => {
        editorRootLogic?.unmount()
        editorRootLogic = undefined
        logic?.unmount()
        databaseLogic?.unmount()
    })

    it('restores a notebook SQL result on remount but still executes an explicit run', async () => {
        const response = { results: [[42]], columns: ['value'], types: [['value', 'UInt8']] }
        const querySpy = jest.spyOn(queryRunner, 'performQuery').mockResolvedValue(response as never)
        const props = { tabId: 'notebook-navigation', mode: SQLEditorMode.Embedded }
        try {
            logic = sqlEditorLogic(props)
            logic.mount()
            await expectLogic(databaseLogic).toFinishAllListeners()
            querySpy.mockClear()
            logic.actions.runQuery('SELECT 42', undefined, true)
            let dataLogic = dataNodeLogic.findMounted({ key: logic.values.dataLogicKey })!
            await expectLogic(dataLogic).toDispatchActions(['loadDataSuccess']).toMatchValues({ response })
            expect(querySpy).toHaveBeenCalledTimes(1)
            expect(querySpy.mock.calls[0][2]).toBe('blocking')
            logic.unmount()

            logic = sqlEditorLogic(props)
            logic.mount()
            await expectLogic(databaseLogic).toFinishAllListeners()
            querySpy.mockClear()
            logic.actions.runQuery('SELECT 42', undefined, true)
            dataLogic = dataNodeLogic.findMounted({ key: logic.values.dataLogicKey })!
            await expectLogic(dataLogic).toFinishAllListeners().toMatchValues({ response })
            expect(querySpy).not.toHaveBeenCalled()

            await expectLogic(dataLogic, () => logic.actions.runQuery('SELECT 42')).toDispatchActions([
                'loadDataSuccess',
            ])
            expect(querySpy).toHaveBeenCalledTimes(1)
            expect(querySpy.mock.calls[0][2]).toBe('force_blocking')
        } finally {
            querySpy.mockRestore()
        }
    })

    it('shows the agent hint for a user-initiated run but not when suppressed', async () => {
        const response = { results: [[1]], columns: ['value'], types: [['value', 'UInt8']] }
        const querySpy = jest.spyOn(queryRunner, 'performQuery').mockResolvedValue(response as never)
        try {
            logic = sqlEditorLogic({ tabId: 'agent-hint', mode: SQLEditorMode.Embedded })
            logic.mount()
            await expectLogic(databaseLogic).toFinishAllListeners()
            jest.mocked(tryShowMCPHint).mockClear()

            logic.actions.runQuery('SELECT 1', undefined, false, true)
            expect(tryShowMCPHint).not.toHaveBeenCalled()

            logic.actions.runQuery('SELECT 1')
            expect(tryShowMCPHint).toHaveBeenCalledWith('sql.execute', { derivedPrompt: 'Run this SQL: SELECT 1' })
        } finally {
            querySpy.mockRestore()
        }
    })

    describe('local draft recovery', () => {
        const mountEditor = (mode = SQLEditorMode.FullScene): void => {
            logic = sqlEditorLogic({ tabId: TAB_ID, mode, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
        }

        it('opens a raw Trino view without unsaved changes', async () => {
            const trinoQuery = {
                ...MOCK_VIEW.query,
                query: 'SELECT * FROM "catalog".schema.events',
                filters: {},
                executionTarget: 'managed_trino',
                sendRawQuery: true,
            }
            useMocks({
                get: {
                    '/api/:scope/:team_id/warehouse_saved_queries/:id/': [200, { ...MOCK_VIEW, query: trinoQuery }],
                },
            })
            mountEditor()
            await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), { open_view: MOCK_VIEW.id }))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()

            expect(logic.values.sourceQuery.source).toMatchObject({
                executionTarget: 'managed_trino',
                sendRawQuery: true,
            })
            expect(logic.values.hasEditorChanges).toBe(false)
        })

        it.each(
            [
                { searchParams: { open_view: MOCK_VIEW.id }, savedQuery: MOCK_VIEW.query.query },
                {
                    searchParams: { open_insight: MOCK_INSIGHT_SHORT_ID },
                    savedQuery: MOCK_INSIGHT_QUERY.source.query,
                },
            ].flatMap((savedItem) =>
                [SQLEditorMode.FullScene, SQLEditorMode.BusinessIntelligence].map((mode) => ({ ...savedItem, mode }))
            )
        )('discards an unrun edit and does not recover it again (%j)', async ({ searchParams, savedQuery, mode }) => {
            mountEditor(mode)
            const editorUrl =
                mode === SQLEditorMode.BusinessIntelligence ? urls.businessIntelligence() : urls.sqlEditor()
            const hashParams =
                mode === SQLEditorMode.BusinessIntelligence
                    ? {
                          mode: BIEditorView.BI,
                          bi: {
                              ...DEFAULT_BI_CONFIG,
                              source: { table: 'events' },
                              rows: [
                                  {
                                      id: 'event',
                                      name: 'event',
                                      expression: 'event',
                                      type: 'string',
                                      source: { table: 'events' },
                                  },
                              ],
                          } satisfies BIConfig,
                      }
                    : undefined
            const worksheetQuery = hashParams ? buildBIQuery(hashParams.bi)!.node : undefined
            const restoredQuery = worksheetQuery?.source.query ?? savedQuery
            if (worksheetQuery) {
                useMocks({
                    get: {
                        '/api/environments/:team_id/insights/': [
                            200,
                            { results: [{ ...MOCK_INSIGHT, query: worksheetQuery }] },
                        ],
                        '/api/:scope/:team_id/warehouse_saved_queries/:id/': [
                            200,
                            { ...MOCK_VIEW, query: worksheetQuery.source },
                        ],
                    },
                })
            }
            await expectLogic(logic, () => router.actions.push(editorUrl, searchParams, hashParams))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
            expect(logic.values.hasEditorChanges).toBe(false)
            const biEditorState = logic.values.activeTab?.biEditorState
            expect(biEditorState?.config.rows).toEqual(hashParams?.bi.rows)

            logic.actions.setQueryInput('SELECT unfinished')
            expect(logic.values.hasEditorChanges).toBe(true)
            expect(logic.values.isSourceQueryLastRun).toBe(false)
            await expectLogic(logic, () => {
                logic.actions.discardChanges()
                expect(logic.values.queryInput).toEqual(restoredQuery)
                expect(logic.values.hasEditorChanges).toBe(false)
            })
                .toFinishAllListeners()
                .toMatchValues({ queryInput: restoredQuery, hasEditorChanges: false })
            expect(logic.values.activeTab?.biEditorState).toEqual(biEditorState)
            expect(router.values.hashParams.q).toEqual(restoredQuery)
            expect(logic.values.activeTab?.view?.id ?? logic.values.activeTab?.insight?.short_id).toEqual(
                searchParams.open_view ?? searchParams.open_insight
            )

            logic.unmount()
            initKeaTests()
            mountEditor(mode)
            await expectLogic(logic, () => router.actions.push(editorUrl, searchParams))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
                .toMatchValues({ queryInput: restoredQuery, hasEditorChanges: false })
        })

        it.each([
            ['SQL', 'SELECT edited', 'SELECT edited', true],
            [
                'visualization node',
                {
                    kind: NodeKind.DataVisualizationNode,
                    source: { kind: NodeKind.HogQLQuery, query: 'SELECT edited' },
                },
                'SELECT edited',
                true,
            ],
            ['number', 5, '5', true],
            [
                'node with a non-string query',
                { kind: NodeKind.DataVisualizationNode, source: { kind: NodeKind.HogQLQuery, query: 5 } },
                MOCK_VIEW.query.query,
                false,
            ],
        ])('opens a view with the %s in the link', async (_, openQuery, expectedQuery, expectedChanges) => {
            mountEditor()
            await expectLogic(logic, () =>
                router.actions.push(urls.sqlEditor(), { open_view: MOCK_VIEW.id, open_query: openQuery })
            )
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
                .toMatchValues({ queryInput: expectedQuery, hasEditorChanges: expectedChanges })
            expect(logic.values.editingView?.id).toBe(MOCK_VIEW.id)
            expect(logic.values.editingView?.query?.query).toBe(MOCK_VIEW.query.query)
        })

        it.each([false, true])('refreshes a discarded draft without overwriting new edits (%s)', async (editAgain) => {
            mountEditor()
            await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), { open_view: MOCK_VIEW.id }))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
            logic.actions.setQueryInput('SELECT unfinished')
            logic.unmount()
            initKeaTests()
            mountEditor()
            await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), { open_view: MOCK_VIEW.id }))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
                .toMatchValues({ queryInput: 'SELECT unfinished', hasEditorChanges: true })
            serverViewQuery = 'SELECT latest_saved'

            await expectLogic(logic, () => {
                logic.actions.discardChanges()
                expect(logic.values.queryInput).toEqual(MOCK_VIEW.query.query)
                if (editAgain) {
                    logic.actions.setQueryInput('SELECT new_edit')
                }
            })
                .toFinishAllListeners()
                .toMatchValues({
                    queryInput: editAgain ? 'SELECT new_edit' : 'SELECT latest_saved',
                    hasEditorChanges: editAgain,
                })
        })

        it.each([
            ['new query', {}, 'SELECT unfinished', 'SELECT unfinished'],
            ['view', { open_view: MOCK_VIEW.id }, 'SELECT unfinished', 'SELECT unfinished'],
            ['insight', { open_insight: MOCK_INSIGHT_SHORT_ID }, 'SELECT unfinished', 'SELECT unfinished'],
            ['cleared view', { open_view: MOCK_VIEW.id }, '', MOCK_VIEW.query.query],
        ])(
            'restores a %s after leaving before the URL debounce',
            async (_, searchParams, editedQuery, restoredQuery) => {
                mountEditor()
                await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), searchParams))
                    .toDispatchActions(['createTab', 'setQueryInput'])
                    .toFinishAllListeners()

                logic.actions.setQueryInput(editedQuery)
                logic.unmount()
                initKeaTests()
                mountEditor()

                await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), searchParams))
                    .toDispatchActions(['createTab', 'setQueryInput'])
                    .toFinishAllListeners()
                    .toMatchValues({ queryInput: restoredQuery })
                    .toNotHaveDispatchedActions(['runQuery'])
            }
        )

        it.each([
            ['discarded', (): void => logic.actions.discardChanges()],
            [
                'saved',
                (): void =>
                    logic.actions.updateViewSuccess({
                        id: MOCK_VIEW.id,
                        query: { kind: NodeKind.HogQLQuery, query: 'SELECT unfinished' },
                        types: [],
                    }),
            ],
        ])('marks a view reopened with unsaved changes until they are %s', async (_, endChanges) => {
            const openView = async (): Promise<void> => {
                await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), { open_view: MOCK_VIEW.id }))
                    .toDispatchActions(['createTab', 'setQueryInput'])
                    .toFinishAllListeners()
            }
            mountEditor()
            await openView()
            logic.actions.setQueryInput('SELECT unfinished')
            expect(logic.values.showsUnsavedViewChangesNotice).toBe(false)
            logic.unmount()
            initKeaTests()
            mountEditor()

            await openView()
            expect(logic.values.showsUnsavedViewChangesNotice).toBe(true)

            endChanges()
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setQueryInput('SELECT new_edit')
            expect(logic.values.showsUnsavedViewChangesNotice).toBe(false)
        })

        it.each([{}, { open_insight: MOCK_INSIGHT_SHORT_ID }])(
            'restores the connection with an unrun query (%j)',
            async (searchParams) => {
                mountEditor()
                await expectLogic(logic, () =>
                    router.actions.push(urls.sqlEditor(), searchParams, { q: 'SELECT 1', c: 'conn-123', raw: '1' })
                )
                    .toDispatchActions(['createTab', 'setQueryInput'])
                    .toFinishAllListeners()
                logic.actions.setQueryInput('SELECT unfinished')
                logic.unmount()
                initKeaTests()
                mountEditor()

                await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), searchParams))
                    .toDispatchActions(['createTab', 'setQueryInput'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        queryInput: 'SELECT unfinished',
                        sourceQuery: partial({ source: partial({ connectionId: 'conn-123', sendRawQuery: true }) }),
                    })
            }
        )

        it.each([
            { param: 'q', query: 'SELECT explicit' },
            { param: 'q', query: '' },
            { param: 'open_query', query: '' },
        ])('prefers explicit SQL over a local draft ($param=$query)', async ({ param, query }) => {
            mountEditor()
            await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), {}, { q: 'SELECT 1' }))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
            logic.actions.setQueryInput('SELECT unfinished')
            logic.unmount()
            initKeaTests()
            mountEditor()

            await expectLogic(logic, () =>
                router.actions.push(
                    urls.sqlEditor(),
                    param === 'open_query' ? { open_query: query } : {},
                    param === 'q' ? { q: query } : {}
                )
            )
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
                .toMatchValues({ queryInput: query })
        })

        it.each(['q', 'open_query'])('applies an explicit empty %s to an already open editor', async (param) => {
            mountEditor()
            await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), {}, { q: 'SELECT 1' }))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
            await expectLogic(logic, () =>
                router.actions.push(
                    urls.sqlEditor(),
                    param === 'open_query' ? { open_query: '' } : {},
                    param === 'q' ? { q: '' } : {}
                )
            )
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
                .toMatchValues({ queryInput: '' })
        })

        it.each(['reload', 'back'])(
            'restores the last keystroke on %s before the URL catches up',
            async (navigation) => {
                mountEditor()
                const staleHash = { q: 'SELECT 1', c: 'conn-123', raw: '1' }
                await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), {}, staleHash))
                    .toDispatchActions(['createTab', 'setQueryInput'])
                    .toFinishAllListeners()
                logic.actions.setQueryInput('SELECT unfinished')
                logic.actions.setSourceQuery({
                    ...logic.values.sourceQuery,
                    source: { ...logic.values.sourceQuery.source, connectionId: undefined, sendRawQuery: undefined },
                })
                logic.unmount()
                initKeaTests()
                router.actions.push(urls.sqlEditor(), {}, staleHash)
                const getEntriesByType = window.performance.getEntriesByType
                window.performance.getEntriesByType = () => [{ type: navigation } as PerformanceNavigationTiming]
                if (navigation === 'back') {
                    router.actions.locationChanged({
                        ...router.values.location,
                        searchParams: {},
                        hashParams: staleHash,
                        url: urls.sqlEditor(),
                        method: 'POP',
                    })
                }
                try {
                    mountEditor()
                    await expectLogic(logic).toDispatchActions(['createTab', 'setQueryInput']).toFinishAllListeners()
                    expect(logic.values.queryInput).toEqual('SELECT unfinished')
                    expect(logic.values.sourceQuery.source.connectionId).toBeUndefined()
                    expect(logic.values.sourceQuery.source.sendRawQuery).toBeUndefined()
                } finally {
                    window.performance.getEntriesByType = getEntriesByType
                }
            }
        )

        it.each([
            ['new', {}],
            [`view:${MOCK_VIEW.id}`, { open_view: MOCK_VIEW.id }],
            [`insight:${MOCK_INSIGHT_SHORT_ID}`, { open_insight: MOCK_INSIGHT_SHORT_ID }],
            [`draft:${MOCK_DRAFT.id}`, { open_draft: MOCK_DRAFT.id }],
        ])('keeps BI and existing SQL working copies separate for %s', async (target, searchParams) => {
            const sqlDraft = sqlEditorDraftStorage(MOCK_DEFAULT_USER.uuid, MOCK_DEFAULT_TEAM.id, target)!
            const biDraft = sqlEditorDraftStorage(MOCK_DEFAULT_USER.uuid, MOCK_DEFAULT_TEAM.id, `bi:${target}`)!
            sqlDraft.set({ q: 'SELECT sql_draft' })
            biDraft.set({ q: 'SELECT bi_draft' })
            logic = sqlEditorLogic({ tabId: TAB_ID, mode: SQLEditorMode.BusinessIntelligence })
            logic.mount()
            draftsLogic.actions.setDrafts([MOCK_DRAFT])
            await expectLogic(logic, () => router.actions.push(urls.businessIntelligence(), searchParams))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
                .toMatchValues({ queryInput: 'SELECT bi_draft' })
            logic.actions.setQueryInput('SELECT edited_bi_draft')
            expect(biDraft.get()?.q).toBe('SELECT edited_bi_draft')
            expect(sqlDraft.get()?.q).toBe('SELECT sql_draft')

            logic.unmount()
            initKeaTests()
            mountEditor()
            draftsLogic.actions.setDrafts([MOCK_DRAFT])
            await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), searchParams))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
                .toMatchValues({ queryInput: 'SELECT sql_draft' })
            logic.actions.setQueryInput('SELECT edited_sql_draft')
            expect(sqlDraft.get()?.q).toBe('SELECT edited_sql_draft')
            expect(biDraft.get()?.q).toBe('SELECT edited_bi_draft')
        })

        it('does not replace this tab with another browser tab’s draft on reload', async () => {
            sqlEditorDraftStorage(MOCK_DEFAULT_USER.uuid, MOCK_DEFAULT_TEAM.id, 'new')?.set({ q: 'SELECT other_tab' })
            sessionStorage.clear()
            router.actions.push(urls.sqlEditor(), {}, { q: 'SELECT this_tab' })
            const getEntriesByType = window.performance.getEntriesByType
            window.performance.getEntriesByType = () => [{ type: 'reload' } as PerformanceNavigationTiming]
            try {
                mountEditor()
                await expectLogic(logic).toDispatchActions(['createTab', 'setQueryInput']).toFinishAllListeners()
                expect(logic.values.queryInput).toEqual('SELECT this_tab')
            } finally {
                window.performance.getEntriesByType = getEntriesByType
            }
        })

        it.each([SQLEditorMode.FullScene, SQLEditorMode.BusinessIntelligence])(
            'recovers unused variable selections with the local draft (%s)',
            async (mode) => {
                const editorUrl =
                    mode === SQLEditorMode.BusinessIntelligence ? urls.businessIntelligence() : urls.sqlEditor()
                const variables = [{ variableId: 'region-id', code_name: 'region', value: 'West', isNull: false }]
                mountEditor(mode)
                await expectLogic(logic, () =>
                    router.actions.push(editorUrl, { open_query: 'SELECT 1' })
                ).toFinishAllListeners()
                logic.actions.setSelectedVariables(variables)
                expect(logic.values.sourceQuery.source.variables).toBeUndefined()
                logic.unmount()
                initKeaTests()
                mountEditor(mode)
                await expectLogic(logic, () => router.actions.push(editorUrl)).toFinishAllListeners()
                expect(logic.values.activeTab?.selectedVariables).toEqual(variables)
                logic.actions.setSelectedVariables([])
                logic.unmount()
                initKeaTests()
                mountEditor(mode)
                await expectLogic(logic, () => router.actions.push(editorUrl)).toFinishAllListeners()
                expect(logic.values.activeTab?.selectedVariables).toEqual([])
            }
        )

        it('uses recovered variable values on the first run of an unchanged saved insight', async () => {
            const query = 'SELECT {variables.region}'
            const selectedVariable = { variableId: 'region-id', code_name: 'region', value: 'West', isNull: false }
            useMocks({
                post: { '/api/environments/:team_id/query/:query_kind/': queryEndpointMock },
                get: {
                    '/api/environments/:team_id/insights/': [
                        200,
                        {
                            results: [
                                {
                                    ...MOCK_INSIGHT,
                                    query: {
                                        ...MOCK_INSIGHT_QUERY,
                                        source: {
                                            ...MOCK_INSIGHT_QUERY.source,
                                            query,
                                            variables: { 'region-id': { ...selectedVariable, value: 'East' } },
                                        },
                                    },
                                },
                            ],
                        },
                    ],
                },
            })
            sqlEditorDraftStorage(
                MOCK_DEFAULT_USER.uuid,
                MOCK_DEFAULT_TEAM.id,
                `insight:${MOCK_INSIGHT_SHORT_ID}`
            )?.set({
                q: query,
                selected_variables: [selectedVariable],
            })
            mountEditor()
            await expectLogic(logic, () =>
                router.actions.push(urls.sqlEditor(), { open_insight: MOCK_INSIGHT_SHORT_ID })
            )
                .toDispatchActions(['runQuery'])
                .toFinishAllListeners()
            const dataLogic = dataNodeLogic.findMounted({ key: logic.values.dataLogicKey })!
            await expectLogic(dataLogic).toDispatchActions(['loadDataSuccess'])
            const requestBodies = await Promise.all(queryEndpointMock.mock.calls.map(([{ request }]) => request.json()))
            const queryRequests = requestBodies
                .map((body) => body.query)
                .filter((request) => request.kind === NodeKind.HogQLQuery)
            expect(queryRequests).toHaveLength(1)
            expect(queryRequests[0].variables).toEqual({ 'region-id': selectedVariable })
        })

        it.each([
            ['keeps the recovered edits on top of', 'accept', 'SELECT unfinished'],
            ['drops the recovered edits for', 'reject', 'SELECT another_edit'],
        ])(
            '%s the newer saved view when the view changed after the edits began',
            async (_name, choice, expectedQuery) => {
                const storedDraft = (): ReturnType<NonNullable<ReturnType<typeof sqlEditorDraftStorage>>['get']> =>
                    sqlEditorDraftStorage(MOCK_DEFAULT_USER.uuid, MOCK_DEFAULT_TEAM.id, `view:${MOCK_VIEW.id}`)!.get()
                serverViewHistoryId = 'original-revision'
                mountEditor()
                await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), { open_view: MOCK_VIEW.id }))
                    .toDispatchActions(['createTab', 'setQueryInput'])
                    .toFinishAllListeners()
                logic.actions.setQueryInput('SELECT unfinished')
                logic.unmount()
                initKeaTests()
                serverViewHistoryId = 'new-revision'
                serverViewQuery = 'SELECT another_edit'
                mountEditor()
                await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), { open_view: MOCK_VIEW.id }))
                    .toDispatchActions(['createTab', 'setQueryInput'])
                    .toFinishAllListeners()

                expect(logic.values).toMatchObject({
                    savedQueryInput: 'SELECT another_edit',
                    suggestionPayload: {
                        originalValue: 'SELECT another_edit',
                        suggestedValue: 'SELECT unfinished',
                        acceptText: 'Keep my edits',
                        rejectText: 'Use saved version',
                    },
                })
                expect(storedDraft()).toMatchObject({
                    q: 'SELECT unfinished',
                    edited_history_id: 'original-revision',
                })

                if (choice === 'accept') {
                    logic.props.editor!.getValue = () => logic.values.suggestedQueryInput
                    logic.actions.onAcceptSuggestedQueryInput()
                } else {
                    logic.actions.onRejectSuggestedQueryInput()
                }
                await expectLogic(logic).toFinishAllListeners()
                expect(logic.values).toMatchObject({
                    queryInput: expectedQuery,
                    savedQueryInput: 'SELECT another_edit',
                    suggestionPayload: null,
                })
                if (choice === 'accept') {
                    expect(logic.values.inProgressViewEdits[MOCK_VIEW.id]).toEqual('new-revision')
                    expect(storedDraft()).toMatchObject({
                        q: 'SELECT unfinished',
                        baseline_query: 'SELECT another_edit',
                        edited_history_id: 'new-revision',
                    })
                } else {
                    expect(storedDraft()).toBeNull()
                }
            }
        )

        it('clears the local draft after reverting to the saved query', async () => {
            mountEditor()
            await expectLogic(logic, () => router.actions.push(urls.sqlEditor(), { open_view: MOCK_VIEW.id }))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
            logic.actions.setQueryInput('SELECT unfinished')
            logic.actions.setQueryInput(MOCK_VIEW.query.query)
            expect(
                sqlEditorDraftStorage(MOCK_DEFAULT_USER.uuid, MOCK_DEFAULT_TEAM.id, `view:${MOCK_VIEW.id}`)?.get()
            ).toBeNull()
        })

        it('does not save embedded editors as the standalone draft', () => {
            logic = sqlEditorLogic({ tabId: TAB_ID, mode: SQLEditorMode.Embedded, monaco: createMockMonaco() })
            logic.mount()
            logic.actions.createTab('SELECT embedded')
            logic.actions.setQueryInput('SELECT unfinished')
            expect(sqlEditorDraftStorage(MOCK_DEFAULT_USER.uuid, MOCK_DEFAULT_TEAM.id, 'new')?.get()).toBeNull()
        })

        it.each([
            ['other user', 'other-user', MOCK_DEFAULT_TEAM.id],
            ['other project', MOCK_DEFAULT_USER.uuid, 99],
        ])('does not restore drafts belonging to an %s', async (_, userUuid, teamId) => {
            sqlEditorDraftStorage(userUuid, teamId, 'new')?.set({ q: 'SELECT private_draft' })
            mountEditor()
            await expectLogic(logic, () => router.actions.push(urls.sqlEditor()))
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toFinishAllListeners()
                .toMatchValues({ queryInput: '' })
        })
    })

    describe('index quickfix', () => {
        // A Monaco model and editor that apply an edit to real text, so a test asserts the resulting
        // SQL rather than the range that produced it. Offsets are UTF-16, as Monaco's are.
        const createQuickfixEditor = (initial: string): any => {
            let value = initial
            const offsetAt = (position: { lineNumber: number; column: number }): number => {
                const lines = value.split('\n')
                let offset = 0
                for (let line = 0; line < position.lineNumber - 1; line++) {
                    offset += lines[line].length + 1
                }
                return offset + position.column - 1
            }
            const model = {
                getValue: () => value,
                getPositionAt: (offset: number) => {
                    const lines = value.slice(0, offset).split('\n')
                    return { lineNumber: lines.length, column: lines[lines.length - 1].length + 1 }
                },
            }
            return {
                getModel: () => model,
                getSelection: () => null,
                getPosition: () => null,
                setModel: jest.fn(),
                focus: jest.fn(),
                getValue: () => value,
                // Diff mode swaps the model under the editor for one holding the suggested query.
                setValue: (next: string) => {
                    value = next
                },
                executeEdits: jest.fn((_source: string, edits: any[]) => {
                    const { range, text } = edits[0]
                    const start = offsetAt({ lineNumber: range.startLineNumber, column: range.startColumn })
                    const end = offsetAt({ lineNumber: range.endLineNumber, column: range.endColumn })
                    value = value.slice(0, start) + text + value.slice(end)
                }),
            }
        }

        // The offsets the backend sends count characters, which is what Python measures.
        const characterOffsetsOf = (statement: string, literal: string): { start: number; end: number } => {
            const characters = Array.from(statement)
            const start = Array.from(statement.slice(0, statement.indexOf(literal))).length
            return {
                start,
                end: start + Array.from(literal).length,
                characters: characters.length,
            } as any
        }

        const mountWithReport = (fullText: string, statement: string, statementOffset: number): any => {
            const editor = createQuickfixEditor(fullText)
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor })
            logic.mount()
            logic.actions.setQueryInput(fullText)
            logic.actions.setActiveQueryText(statement, statementOffset)
            logic.actions.setMetadataLoading(false)
            logic.actions.setMetadata({ query: statement } as HogQLMetadataResponse)
            return editor
        }

        it('replaces the literal the offsets point at', () => {
            const query = 'select 1 from events where properties.$browser_version = 120'
            const editor = mountWithReport(query, query, 0)

            logic.actions.applyIndexQuickfix({ ...characterOffsetsOf(query, '120'), text: "'120'" })

            expect(editor.getValue()).toBe("select 1 from events where properties.$browser_version = '120'")
        })

        it('replaces the right literal when an emoji shifts the character count', () => {
            // The parser counts the emoji as one character and Monaco as two, so applying the raw
            // offset selects ' 12' and writes ='120'0.
            const query = "select '😀' from events where properties.$browser_version = 120"
            const editor = mountWithReport(query, query, 0)

            logic.actions.applyIndexQuickfix({ ...characterOffsetsOf(query, '120'), text: "'120'" })

            expect(editor.getValue()).toBe("select '😀' from events where properties.$browser_version = '120'")
        })

        it('replaces inside the statement the report describes, not the first one', () => {
            const first = 'select 1 from events;\n'
            const statement = 'select 2 from events where properties.$browser_version = 120'
            const editor = mountWithReport(first + statement, statement, first.length)

            logic.actions.applyIndexQuickfix({ ...characterOffsetsOf(statement, '120'), text: "'120'" })

            expect(editor.getValue()).toBe(first + "select 2 from events where properties.$browser_version = '120'")
        })

        it('does not edit when the report describes text the editor no longer holds', () => {
            const query = 'select 1 from events where properties.$browser_version = 120'
            const editor = mountWithReport(query, query, 0)
            logic.actions.setMetadata({
                query: 'select 1 from events where properties.other = 120',
            } as HogQLMetadataResponse)

            logic.actions.applyIndexQuickfix({ ...characterOffsetsOf(query, '120'), text: "'120'" })

            expect(editor.executeEdits).not.toHaveBeenCalled()
            expect(editor.getValue()).toBe(query)
        })

        it('does not edit the suggested query while a suggestion diff is open', () => {
            // In diff mode the editor holds the suggestion, while the offsets index the text behind
            // it, so an edit here would splice into the wrong string.
            const query = 'select 1 from events where properties.$browser_version = 120'
            const suggestion = 'select 42 from events where properties.other = 1'
            const editor = mountWithReport(query, query, 0)
            // Diff mode points `props.editor` at the modified sub-editor, whose model holds the
            // suggestion. Setting the model is what makes this the diff case; the suggestion action
            // itself also touches tab and router state, which would leak into later tests.
            editor.setValue(suggestion)

            logic.actions.applyIndexQuickfix({ ...characterOffsetsOf(query, '120'), text: "'120'" })

            expect(editor.getValue()).toBe(suggestion)
        })
    })

    describe('indexReportStale', () => {
        const mountLogic = (): void => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
        }

        it.each([
            [
                'the report describes the whole editor text and there is no active statement',
                'select 1',
                null,
                'select 1',
                false,
                false,
            ],
            ['the report describes the active statement', 'select 1;\nselect 2', 'select 2', 'select 2', false, false],
            ['the editor text has moved on from the report', 'select 2', null, 'select 1', false, true],
            ['a refresh is in flight', 'select 1', null, 'select 1', true, true],
        ])(
            'is %s',
            (
                _name: string,
                queryInput: string,
                activeQueryText: string | null,
                analyzed: string,
                metadataLoading: boolean,
                expected: boolean
            ) => {
                mountLogic()
                logic.actions.setQueryInput(queryInput)
                logic.actions.setActiveQueryText(activeQueryText, 0)
                logic.actions.setMetadata({ query: analyzed } as HogQLMetadataResponse)
                logic.actions.setMetadataLoading(metadataLoading)

                expect(logic.values.indexReportStale).toBe(expected)
            }
        )
    })

    it('keeps configured filters when the filters placeholder is removed from the query text', () => {
        logic = sqlEditorLogic({
            tabId: TAB_ID,
            monaco: createMockMonaco(),
            editor: createMockEditor(),
        })
        logic.mount()

        logic.actions.setSourceQuery({
            kind: NodeKind.DataVisualizationNode,
            source: {
                kind: NodeKind.HogQLQuery,
                query: 'SELECT * FROM events WHERE {filters}',
                filters: {
                    filterTestAccounts: true,
                },
            },
            display: ChartDisplayType.Auto,
        })
        logic.actions.setQueryInput('SELECT * FROM events WHERE {filters}')

        logic.actions.setQueryInput('SELECT * FROM events')

        expect((logic.values.sourceQuery.source as HogQLQuery).filters).toEqual({
            filterTestAccounts: true,
        })
    })

    it('does not count a commented filters placeholder as active', () => {
        logic = sqlEditorLogic({
            tabId: TAB_ID,
            monaco: createMockMonaco(),
            editor: createMockEditor(),
        })
        logic.mount()

        logic.actions.setQueryInput('SELECT * FROM events\n-- WHERE {filters}')

        expect(logic.values.hasFiltersPlaceholder).toBe(false)
    })

    it('keeps the same bindings reference when an edit does not change the placeholder', () => {
        logic = sqlEditorLogic({
            tabId: TAB_ID,
            monaco: createMockMonaco(),
            editor: createMockEditor(),
        })
        logic.mount()

        logic.actions.setQueryInput('SELECT * FROM events WHERE {filters(created_at AS timestamp)}')
        const bindings = logic.values.filtersPlaceholderBindings

        logic.actions.setQueryInput('SELECT *, 1 FROM events WHERE {filters(created_at AS timestamp)}')

        expect(bindings).toEqual(['timestamp'])
        expect(logic.values.filtersPlaceholderBindings).toBe(bindings)
    })

    it('restores filters from the URL hash', async () => {
        const filters: HogQLFilters = {
            dateRange: {
                date_from: '-7d',
                date_to: null,
            },
            filterTestAccounts: true,
        }

        logic = sqlEditorLogic({
            tabId: TAB_ID,
            monaco: createMockMonaco(),
            editor: createMockEditor(),
        })
        logic.mount()

        router.actions.push(urls.sqlEditor(), undefined, {
            q: 'SELECT * FROM events WHERE {filters}',
            filters,
        })

        await expectLogic(logic)
            .toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])
            .toMatchValues({
                sourceQuery: partial({
                    source: partial({
                        filters,
                    }),
                }),
            })
    })

    it('syncs filters to the URL hash and removes them after reset', async () => {
        const filters: HogQLFilters = {
            dateRange: {
                date_from: '-30d',
                date_to: null,
            },
            filterTestAccounts: true,
        }

        logic = sqlEditorLogic({
            tabId: TAB_ID,
            monaco: createMockMonaco(),
            editor: createMockEditor(),
        })
        logic.mount()

        logic.actions.createTab('SELECT * FROM events WHERE {filters}')
        await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

        logic.actions.setSourceQuery({
            ...logic.values.sourceQuery,
            source: {
                ...logic.values.sourceQuery.source,
                filters,
            },
        })
        await new Promise((resolve) => setTimeout(resolve, 0))

        expect(router.values.hashParams.filters).toEqual(filters)

        logic.actions.setSourceQuery({
            ...logic.values.sourceQuery,
            source: {
                ...logic.values.sourceQuery.source,
                filters: {},
            },
        })
        await new Promise((resolve) => setTimeout(resolve, 0))

        expect(router.values.hashParams.filters).toBeUndefined()
    })

    it('syncs filters to the URL hash when the query is empty', async () => {
        const filters: HogQLFilters = {
            filterTestAccounts: true,
        }

        logic = sqlEditorLogic({
            tabId: TAB_ID,
            monaco: createMockMonaco(),
            editor: createMockEditor(),
        })
        logic.mount()

        logic.actions.createTab()
        await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

        expect(logic.values.queryInput).toEqual('')

        logic.actions.setSourceQuery({
            ...logic.values.sourceQuery,
            source: {
                ...logic.values.sourceQuery.source,
                filters,
            },
        })
        await new Promise((resolve) => setTimeout(resolve, 0))

        expect(router.values.hashParams.filters).toEqual(filters)
    })

    describe('title section', () => {
        it.each([
            [null, 'SQL query'],
            [MOCK_INSIGHT, MOCK_INSIGHT.name],
        ])('builds a SQL notebook with the source title', (editingInsight, expectedTitle) => {
            const notebook = buildSqlNotebook('SELECT * FROM events LIMIT 10', null, editingInsight)
            expect(notebook).toMatchObject({
                title: expectedTitle,
                content: [
                    {
                        type: NotebookNodeType.SQLV2,
                        attrs: {
                            nodeId: expect.any(String),
                            code: 'SELECT * FROM events LIMIT 10',
                            returnVariable: '',
                            edit: true,
                        },
                    },
                ],
            })
            const markdown = getMarkdownNotebookMarkdown(defaultNotebookContent(notebook.title, notebook.content))
            expect(markdown).not.toContain('hideFilters')
        })

        it('shows loading view title when opening a view from URL before view loads', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            window.history.replaceState({}, '', `${urls.sqlEditor()}?open_view=test-view`)

            expect(editorRootLogic.values.titleSectionProps.name).toEqual('Loading view...')
        })

        it('shows loading insight title when opening an insight from URL before insight loads', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            window.history.replaceState({}, '', `${urls.sqlEditor()}?open_insight=${MOCK_INSIGHT_SHORT_ID}`)

            expect(editorRootLogic.values.titleSectionProps.name).toEqual('Loading insight...')
        })

        it('closes an insight into an unsaved query without clearing SQL or visualization settings', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            window.history.replaceState(
                {},
                '',
                `${urls.sqlEditor()}?open_insight=${MOCK_INSIGHT.short_id}#${JSON.stringify({ insight: MOCK_INSIGHT.short_id })}`
            )
            logic.actions.createTab(MOCK_INSIGHT_QUERY.source.query, undefined, MOCK_INSIGHT)
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            logic.actions.setSourceQuery({
                ...MOCK_INSIGHT_QUERY,
                display: ChartDisplayType.BoldNumber,
            })
            logic.actions.setInsightLoading(true)
            logic.actions.closeEditingObject()

            await expectLogic(logic)
                .toDispatchActions(['closeEditingObject', 'setInsightLoading', 'setViewLoading', 'updateTab'])
                .toMatchValues({
                    editingInsight: null,
                    insightLoading: false,
                    queryInput: MOCK_INSIGHT_QUERY.source.query,
                    sourceQuery: partial({
                        display: ChartDisplayType.BoldNumber,
                    }),
                })

            expect(editorRootLogic.values.titleSectionProps).toMatchObject({
                name: 'New SQL query',
            })
            expect(editorRootLogic.values.projectTreeRef).toBeNull()
            expect(window.location.hash).not.toContain('insight')
            expect(window.location.search).not.toContain('open_insight')
        })

        it('closes a view into an unsaved query without clearing SQL or visualization settings', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            window.history.replaceState(
                {},
                '',
                `${urls.sqlEditor()}?open_view=${MOCK_VIEW.id}#${JSON.stringify({ view: MOCK_VIEW.id })}`
            )
            logic.actions.createTab(MOCK_VIEW.query.query, MOCK_VIEW)
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            logic.actions.setSourceQuery({
                kind: NodeKind.DataVisualizationNode,
                source: {
                    kind: NodeKind.HogQLQuery,
                    query: MOCK_VIEW.query.query,
                },
                display: ChartDisplayType.ActionsBar,
            })
            logic.actions.setViewLoading(true)
            logic.actions.closeEditingObject()

            await expectLogic(logic)
                .toDispatchActions(['closeEditingObject', 'setInsightLoading', 'setViewLoading', 'updateTab'])
                .toMatchValues({
                    editingView: undefined,
                    viewLoading: false,
                    queryInput: MOCK_VIEW.query.query,
                    sourceQuery: partial({
                        display: ChartDisplayType.ActionsBar,
                    }),
                })

            expect(editorRootLogic.values.titleSectionProps).toMatchObject({
                name: 'New SQL query',
            })
            expect(window.location.hash).not.toContain('view')
            expect(window.location.search).not.toContain('open_view')
        })
    })

    describe('beforeUnmount disposes tracked Monaco models', () => {
        function createTrackedModel(): { model: any; dispose: jest.Mock } {
            const dispose = jest.fn()
            const model = {
                dispose,
                isDisposed: () => false,
                codeEditorLogic: { sentinel: true },
            }
            return { model, dispose }
        }

        it('clears codeEditorLogic and calls dispose on every tracked model when the logic unmounts', () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            const tracked = [createTrackedModel(), createTrackedModel()]
            logic.cache.createdModels = tracked.map((t) => t.model)

            logic.unmount()
            logic = undefined as any

            for (const { model, dispose } of tracked) {
                expect(model.codeEditorLogic).toBeUndefined()
                expect(dispose).toHaveBeenCalledTimes(1)
            }
        })

        it('clears codeEditorLogic even when model.dispose throws', () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            const dispose = jest.fn(() => {
                throw new Error('already disposed')
            })
            const model: any = {
                dispose,
                isDisposed: () => false,
                codeEditorLogic: { sentinel: true },
            }
            logic.cache.createdModels = [model]

            logic.unmount()
            logic = undefined as any

            expect(model.codeEditorLogic).toBeUndefined()
            expect(dispose).toHaveBeenCalledTimes(1)
        })
    })

    describe('getDisplayTypeToSaveInsight', () => {
        it.each([
            {
                name: 'saves table when results tab is selected',
                outputTab: OutputTab.Results,
                sourceQueryDisplay: ChartDisplayType.Auto,
                effectiveVisualizationType: ChartDisplayType.ActionsBar,
                expected: ChartDisplayType.ActionsTable,
            },
            {
                name: 'saves explicit display from source query when not auto',
                outputTab: OutputTab.Visualization,
                sourceQueryDisplay: ChartDisplayType.ActionsAreaGraph,
                effectiveVisualizationType: ChartDisplayType.ActionsBar,
                expected: ChartDisplayType.ActionsAreaGraph,
            },
            {
                name: 'saves effective visualization when source query is auto',
                outputTab: OutputTab.Visualization,
                sourceQueryDisplay: ChartDisplayType.Auto,
                effectiveVisualizationType: ChartDisplayType.BoldNumber,
                expected: ChartDisplayType.BoldNumber,
            },
            {
                name: 'saves visualization when both outputs are selected',
                outputTab: OutputTab.Both,
                sourceQueryDisplay: ChartDisplayType.Auto,
                effectiveVisualizationType: ChartDisplayType.BoldNumber,
                expected: ChartDisplayType.BoldNumber,
            },
            {
                name: 'falls back to line graph when there is no effective visualization',
                outputTab: OutputTab.Visualization,
                sourceQueryDisplay: ChartDisplayType.Auto,
                effectiveVisualizationType: undefined,
                expected: ChartDisplayType.ActionsLineGraph,
            },
        ])('$name', ({ outputTab, sourceQueryDisplay, effectiveVisualizationType, expected }) => {
            expect(getDisplayTypeToSaveInsight(outputTab, sourceQueryDisplay, effectiveVisualizationType)).toEqual(
                expected
            )
        })
    })

    describe('open_insight URL parameter', () => {
        it.each([
            [undefined, 'managed_trino', 'managed_trino'],
            ['managed_trino', 'posthog', undefined],
            ['managed_trino', undefined, 'managed_trino'],
        ] as const)('restores saved target %s with URL override %s', async (savedTarget, urlTarget, expectedTarget) => {
            const savedQuery = MOCK_INSIGHT_QUERY
            const query: DataVisualizationNode = {
                ...savedQuery,
                source: { ...savedQuery.source, executionTarget: savedTarget },
            }
            const getInsight = jest.spyOn(insightsApi, 'getByShortId').mockResolvedValueOnce({ ...MOCK_INSIGHT, query })
            try {
                logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
                logic.mount()
                router.actions.push(
                    urls.sqlEditor(),
                    { open_insight: MOCK_INSIGHT_SHORT_ID },
                    { q: savedQuery.source.query, ...(urlTarget ? { engine: urlTarget } : {}) }
                )
                await expectLogic(logic).toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                expect(logic.values.sourceQuery.source.executionTarget).toEqual(expectedTarget)
                expect(router.values.hashParams.engine).toEqual(urlTarget ?? expectedTarget)
            } finally {
                getInsight.mockRestore()
            }
        })

        it.each([MOCK_INSIGHT_SHORT_ID, MOCK_DATA_TABLE_INSIGHT_SHORT_ID])(
            'sets the editing insight and file tree reference when opening %s',
            async (shortId) => {
                logic = sqlEditorLogic({
                    tabId: TAB_ID,
                    monaco: createMockMonaco(),
                    editor: createMockEditor(),
                })
                logic.mount()
                editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
                editorRootLogic.mount()

                expect(editorRootLogic.values.projectTreeRef).toBeNull()
                router.actions.push(urls.sqlEditor(), { open_insight: shortId })

                await expectLogic(logic)
                    .toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                    .toMatchValues({
                        editingInsight: partial({
                            short_id: shortId,
                        }),
                    })
                expect(editorRootLogic.values.projectTreeRef).toEqual({ type: 'insight', ref: shortId })
            }
        )

        it.each([
            ['found', MOCK_INSIGHT],
            ['not found', null],
        ] as const)('shows initial loading until the insight resolves: %s', async (_, insight) => {
            jest.useFakeTimers()
            let resolveInsight!: (insight: InsightModel | null) => void
            const getInsight = jest.spyOn(insightsApi, 'getByShortId').mockImplementationOnce(
                () =>
                    new Promise((resolve) => {
                        resolveInsight = resolve
                    })
            )
            try {
                logic = sqlEditorLogic({ tabId: TAB_ID })
                logic.mount()
                router.actions.push(urls.sqlEditor(), { open_insight: MOCK_INSIGHT_SHORT_ID })

                expect(logic.values.insightLoading).toBe(true)
                expect(logic.values.queryInput).toBe(null)
                expect(getInsight).not.toHaveBeenCalled()

                sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
                await jest.advanceTimersByTimeAsync(300)
                expect(getInsight).toHaveBeenCalled()
                expect(logic.values.insightLoading).toBe(true)

                resolveInsight(insight)
                await jest.advanceTimersByTimeAsync(0)
                expect(logic.values.insightLoading).toBe(false)
                expect(logic.values.queryInput).toBe(insight ? MOCK_INSIGHT_QUERY.source.query : null)
            } finally {
                getInsight.mockRestore()
                jest.useRealTimers()
            }
        })

        it('opens the insight when Monaco loads after the URL handler stops waiting for it', async () => {
            jest.useFakeTimers()
            try {
                logic = sqlEditorLogic({ tabId: TAB_ID })
                logic.mount()

                router.actions.push(urls.sqlEditor(), { open_insight: MOCK_INSIGHT_SHORT_ID })
                await jest.advanceTimersByTimeAsync(11_000)
                await expectLogic(logic).toNotHaveDispatchedActions(['editInsight'])
                expect(logic.values.insightLoading).toBe(true)
            } finally {
                jest.useRealTimers()
            }

            sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })

            await expectLogic(logic)
                .toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                .toMatchValues({
                    insightLoading: false,
                    editingInsight: partial({
                        short_id: MOCK_INSIGHT_SHORT_ID,
                    }),
                })
        })

        it('does not open an older URL target over a newer one when Monaco loads between their timeouts', async () => {
            jest.useFakeTimers()
            try {
                logic = sqlEditorLogic({ tabId: TAB_ID })
                logic.mount()

                router.actions.push(urls.sqlEditor(), { open_insight: MOCK_INSIGHT_SHORT_ID })
                await jest.advanceTimersByTimeAsync(5_000)
                router.actions.push(urls.sqlEditor(), { open_query: 'SELECT 2' })
                await jest.advanceTimersByTimeAsync(6_000)

                sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
                await jest.advanceTimersByTimeAsync(1_000)
            } finally {
                jest.useRealTimers()
            }

            await expectLogic(logic).toNotHaveDispatchedActions(['editInsight']).toMatchValues({
                queryInput: 'SELECT 2',
            })
        })

        it('preserves editingInsight when reopening after starting from a new SQL tab', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            logic.actions.createTab('SELECT 1')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            router.actions.push(urls.sqlEditor(), { open_insight: MOCK_INSIGHT_SHORT_ID })

            await expectLogic(logic)
                .toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                .toMatchValues({
                    editingInsight: partial({
                        short_id: MOCK_INSIGHT_SHORT_ID,
                    }),
                })
        })

        it('wraps a DataTableNode insight into a DataVisualizationNode so saves do not fail', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            router.actions.push(urls.sqlEditor(), { open_insight: MOCK_DATA_TABLE_INSIGHT_SHORT_ID })

            await expectLogic(logic)
                .toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                .toMatchValues({
                    editingInsight: partial({
                        short_id: MOCK_DATA_TABLE_INSIGHT_SHORT_ID,
                    }),
                    sourceQuery: partial({
                        kind: NodeKind.DataVisualizationNode,
                        source: partial({
                            kind: NodeKind.HogQLQuery,
                            query: (MOCK_DATA_TABLE_INSIGHT_QUERY.source as HogQLQuery).query,
                        }),
                    }),
                })

            // The button should not appear "dirty" immediately after load
            expect(editorRootLogic.values.updateInsightButtonEnabled).toEqual(false)
        })

        it('applies filters from the URL hash on top of the opened insight so view-mode filter edits can be saved', async () => {
            // The insight scene's Edit button carries unsaved view-mode filter edits via
            // urls.sqlEditor({ insightShortId, filters }) — they must land in sourceQuery
            // (not the saved insight's filters) with the tab still bound to the insight,
            // so Update insight is enabled and persists them.
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            const filters: HogQLFilters = { dateRange: { date_from: '-30d', date_to: null } }
            router.actions.push(urls.sqlEditor({ insightShortId: MOCK_INSIGHT_SHORT_ID, filters }))

            await expectLogic(logic)
                .toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                .toMatchValues({
                    editingInsight: partial({
                        short_id: MOCK_INSIGHT_SHORT_ID,
                    }),
                    sourceQuery: partial({
                        source: partial({
                            query: (MOCK_INSIGHT_QUERY.source as HogQLQuery).query,
                            filters: partial({ dateRange: partial({ date_from: '-30d' }) }),
                        }),
                    }),
                })

            expect(editorRootLogic.values.updateInsightButtonEnabled).toEqual(true)
        })

        it('enables Update insight for unrun SQL edits, even when the visualization still shows the saved query', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            router.actions.push(urls.sqlEditor(), { open_insight: MOCK_INSIGHT_SHORT_ID })

            await expectLogic(logic)
                .toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                .toMatchValues({
                    editingInsight: partial({ short_id: MOCK_INSIGHT_SHORT_ID }),
                })

            // Mount dataVisualizationLogic with the saved query, mirroring what BindLogic
            // does in production. This is the state right after the insight finishes loading.
            const dataLogicKey = logic.values.dataLogicKey
            const visualizationLogic = dataVisualizationLogic({
                key: dataLogicKey,
                query: MOCK_INSIGHT_QUERY,
                dataNodeCollectionId: dataLogicKey,
            })
            visualizationLogic.mount()

            logic.actions.setSourceQuery({
                ...MOCK_INSIGHT_QUERY,
                source: { ...MOCK_INSIGHT_QUERY.source, variables: {} },
            })
            expect(logic.values.hasEditorChanges).toEqual(false)
            expect(editorRootLogic.values.updateInsightButtonEnabled).toEqual(false)

            logic.actions.setQueryInput('SELECT count() FROM events WHERE event = $pageview')
            expect(editorRootLogic.values.updateInsightButtonEnabled).toEqual(true)
            expect(logic.values.isSourceQueryLastRun).toEqual(false)

            // Simulate runQuery firing setSourceQuery with a different SQL string.
            // dataVisualizationLogic.values.query still mirrors the OLD query at this point —
            // in production it only catches up after React re-renders and propsChanged fires.
            // The selector must reflect the change immediately so the user can save.
            logic.actions.setSourceQuery({
                ...MOCK_INSIGHT_QUERY,
                source: { ...MOCK_INSIGHT_QUERY.source, query: 'SELECT count() FROM events WHERE event = $pageview' },
            })

            expect(editorRootLogic.values.updateInsightButtonEnabled).toEqual(true)

            visualizationLogic.unmount()
        })

        it('does not dispatch syncUrlWithQuery before the API responds', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), { open_insight: MOCK_INSIGHT_SHORT_ID })

            // Wait for the API response and the resulting actions, but verify
            // syncUrlWithQuery was NOT dispatched during the API wait
            await expectLogic(logic)
                .toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                .toNotHaveDispatchedActions(['syncUrlWithQuery'])
        })
    })

    describe('open_query URL parameter', () => {
        it.each([NodeKind.InsightActorsQuery, NodeKind.FunnelsActorsQuery])(
            'does not execute a URL-supplied %s',
            async (kind) => {
                const performQuery = jest.spyOn(queryRunner, 'performQuery')
                try {
                    logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
                    logic.mount()
                    router.actions.push(urls.sqlEditor(), {
                        open_query: {
                            kind: NodeKind.DataTableNode,
                            source: { kind: NodeKind.ActorsQuery, source: { kind }, select: ['sleep(10)'] },
                        },
                    })
                    await expectLogic(logic).toDispatchActions(['createTab']).toNotHaveDispatchedActions(['runQuery'])
                    expect(performQuery.mock.calls.some(([query]) => query.kind === NodeKind.ActorsQuery)).toBe(false)
                    expect(logic.values.insightLoading).toBe(false)
                } finally {
                    performQuery.mockRestore()
                }
            }
        )

        const STACKED_BAR_NODE: DataVisualizationNode = {
            kind: NodeKind.DataVisualizationNode,
            source: {
                kind: NodeKind.HogQLQuery,
                query: 'SELECT toStartOfDay(timestamp) AS day, event, count() FROM events GROUP BY day, event',
            },
            display: ChartDisplayType.ActionsStackedBar,
            chartSettings: { seriesBreakdownColumn: 'event' },
        }

        it('adopts visualization settings without auto-running when opening a serialized DataVisualizationNode', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.insightNew({ query: STACKED_BAR_NODE }))

            // open_query is URL-controlled, so the node is prefilled but never auto-run
            await expectLogic(logic)
                .toDispatchActions(['createTab', 'setSourceQuery'])
                .toNotHaveDispatchedActions(['runQuery'])
                .toMatchValues({
                    queryInput: STACKED_BAR_NODE.source.query,
                    sourceQuery: partial({
                        display: ChartDisplayType.ActionsStackedBar,
                        chartSettings: partial({ seriesBreakdownColumn: 'event' }),
                    }),
                })
        })

        it('keeps the default visualization and does not auto-run for a plain SQL string', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor({ query: 'SELECT 1' }))

            await expectLogic(logic)
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toNotHaveDispatchedActions(['runQuery'])
                .toMatchValues({
                    queryInput: 'SELECT 1',
                    sourceQuery: partial({ display: ChartDisplayType.Auto }),
                })
        })

        it('does not crash and falls back to an empty query for a malformed node with no source', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), { open_query: { kind: NodeKind.DataVisualizationNode } })

            await expectLogic(logic)
                .toDispatchActions(['createTab'])
                .toNotHaveDispatchedActions(['setSourceQuery', 'runQuery'])
                .toMatchValues({
                    queryInput: null,
                    sourceQuery: partial({ display: ChartDisplayType.Auto }),
                })
        })
    })

    describe('edit_metric URL parameter', () => {
        it('binds the update target to the server-loaded metric query, ignoring URL-supplied open_query', async () => {
            // Guards against re-binding the "Update metric" button to attacker-controlled
            // open_query SQL: a crafted link must not overwrite a teammate's metric.
            useMocks({
                get: {
                    '/api/projects/:team_id/data_catalog/metrics/my_metric/': [
                        200,
                        {
                            name: 'my_metric',
                            definition: { kind: NodeKind.HogQLQuery, query: 'SELECT count() FROM events' },
                        },
                    ],
                },
            })

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), {
                source: 'metric',
                edit_metric: 'my_metric',
                open_query: 'SELECT * FROM sensitive_table',
            })

            await expectLogic(logic)
                .toDispatchActions(['createTab', 'setQueryInput'])
                .toNotHaveDispatchedActions(['runQuery'])
                .toMatchValues({
                    queryInput: 'SELECT count() FROM events',
                    editingMetricName: 'my_metric',
                })
        })

        it('names the breadcrumb and title after the opened metric', async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/data_catalog/metrics/my_metric/': [
                        200,
                        {
                            name: 'my_metric',
                            definition: { kind: NodeKind.HogQLQuery, query: 'SELECT count() FROM events' },
                        },
                    ],
                },
            })

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            router.actions.push(urls.sqlEditor(), { source: 'metric', edit_metric: 'my_metric' })

            await expectLogic(logic).toDispatchActions(['createTab', 'setQueryInput'])

            expect(editorRootLogic.values.titleSectionProps).toMatchObject({
                name: 'my_metric',
                forceBackTo: { path: urls.dataCatalogMetric('my_metric') },
            })
            expect(editorRootLogic.values.breadcrumbs.map((crumb) => crumb.name)).toEqual(['SQL query', 'my_metric'])
        })

        it('opens another metric when the editor already holds a query', async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/data_catalog/metrics/:name/': (req: any) => [
                        200,
                        {
                            name: req.params.name,
                            definition: {
                                kind: NodeKind.HogQLQuery,
                                query: `SELECT '${req.params.name}'`,
                                ...(req.params.name === 'first_metric' && {
                                    filters: { dateRange: { date_from: '-7d' } },
                                }),
                            },
                        },
                    ],
                },
            })

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), { source: 'metric', edit_metric: 'first_metric' })
            await expectLogic(logic).toDispatchActions(['createTab', 'setSourceQuery']).toMatchValues({
                queryInput: "SELECT 'first_metric'",
                editingMetricName: 'first_metric',
            })

            router.actions.push(urls.sqlEditor(), { source: 'metric', edit_metric: 'second_metric' })
            await expectLogic(logic)
                .toDispatchActions(['createTab', 'setSourceQuery'])
                .toMatchValues({
                    queryInput: "SELECT 'second_metric'",
                    editingMetricName: 'second_metric',
                    sourceQuery: partial({ source: { kind: NodeKind.HogQLQuery, query: "SELECT 'second_metric'" } }),
                })
        })

        it.each([
            ['a metric that cannot be loaded', [404], null],
            [
                'a metric defined by an insight query',
                [200, { name: 'my_metric', definition: { kind: NodeKind.TrendsQuery, series: [] } }],
                null,
            ],
            ['a stub metric', [200, { name: 'my_metric', definition: null }], 'my_metric'],
        ])('opens %s in an empty tab', async (_case, response, expectedMetricName) => {
            useMocks({ get: { '/api/projects/:team_id/data_catalog/metrics/my_metric/': response } })

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            logic.actions.setQueryInput('SELECT 1')

            router.actions.push(urls.sqlEditor(), { source: 'metric', edit_metric: 'my_metric' })

            await expectLogic(logic)
                .toDispatchActions(['createTab', 'setSourceQuery'])
                .toMatchValues({ editingMetricName: expectedMetricName, queryInput: '' })
        })

        it('keeps the latest metric when an earlier request answers last', async () => {
            let releaseSlowMetric: () => void = () => {}
            const slowMetricReleased = new Promise<void>((resolve) => {
                releaseSlowMetric = resolve
            })
            useMocks({
                get: {
                    '/api/projects/:team_id/data_catalog/metrics/:name/': async (req: any) => {
                        if (req.params.name === 'slow_metric') {
                            await slowMetricReleased
                        }
                        return [
                            200,
                            {
                                name: req.params.name,
                                definition: { kind: NodeKind.HogQLQuery, query: `SELECT '${req.params.name}'` },
                            },
                        ]
                    },
                },
            })

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), { source: 'metric', edit_metric: 'slow_metric' })
            router.actions.push(urls.sqlEditor(), { source: 'metric', edit_metric: 'fast_metric' })
            await expectLogic(logic)
                .toDispatchActions(['createTab', 'setSourceQuery'])
                .toMatchValues({ editingMetricName: 'fast_metric' })

            releaseSlowMetric()

            await expectLogic(logic).toFinishAllListeners().toMatchValues({
                queryInput: "SELECT 'fast_metric'",
                editingMetricName: 'fast_metric',
            })
        })

        it('does not request or bind a traversal-shaped edit_metric name', async () => {
            // edit_metric is interpolated into the request path unencoded, so a "../"-shaped
            // name must be rejected before it can reach another project's metric.
            const retrieveMock = jest.fn(() => [200, { name: 'x', definition: { query: 'SELECT 1' } }])
            useMocks({
                get: {
                    '/api/projects/:team_id/data_catalog/metrics/:name/': retrieveMock,
                },
            })

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), {
                source: 'metric',
                edit_metric: '../../../1/data_catalog/metrics/other',
            })

            await expectLogic(logic).toDispatchActions(['createTab']).toMatchValues({ editingMetricName: null })
            expect(retrieveMock).not.toHaveBeenCalled()
        })
    })

    describe('Save as metric', () => {
        const PREFILL = {
            name: 'monthly_active_users',
            display_name: 'Monthly active users',
            description: 'Unique users seen in the last 30 days',
            unit: 'users',
        }

        function mountEditor(): void {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
        }

        it('picks up a prefill written by urls.sqlEditor', async () => {
            mountEditor()

            router.actions.push(urls.sqlEditor({ source: 'metric', metricPrefill: PREFILL }))

            await expectLogic(logic).toDispatchActions(['setMetricPrefill']).toMatchValues({ metricPrefill: PREFILL })
        })

        it.each([
            ['a bare string', 'monthly_active_users'],
            ['an array', ['monthly_active_users']],
            ['keys the dialog does not accept', { definition: 'SELECT 1', owner: 'me' }],
            ['non-string values', { name: 42, description: true }],
        ])('leaves an existing prefill untouched when the param is %s', async (_case, metricPrefill) => {
            mountEditor()
            logic.actions.setMetricPrefill(PREFILL)

            router.actions.push(urls.sqlEditor(), { source: 'metric', metric_prefill: metricPrefill })

            await expectLogic(logic).toDispatchActions(['createTab']).toMatchValues({ metricPrefill: PREFILL })
        })

        it('seeds the save modal with the prefill', async () => {
            mountEditor()
            logic.actions.setMetricPrefill(PREFILL)

            logic.actions.saveAsMetric()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.saveAsMetricModal?.prefill).toEqual(PREFILL)
        })

        it.each([
            [
                'posts the optional fields when they are filled in',
                PREFILL,
                { display_name: 'Monthly active users', unit: 'users' },
            ],
            [
                'posts blank optional fields as blank, so an overwrite clears them',
                { ...PREFILL, display_name: '', unit: '' },
                { display_name: '', unit: '' },
            ],
        ])('%s', async (_case, fields, expectedOptionalFields) => {
            let createBody: Record<string, any> | undefined
            let approvals = 0
            useMocks({
                post: {
                    '/api/projects/:team_id/data_catalog/metrics/': async ({ request }) => {
                        createBody = (await request.json()) as Record<string, any>
                        return [200, { name: fields.name }]
                    },
                    '/api/projects/:team_id/data_catalog/metrics/:name/approve/': () => {
                        approvals += 1
                        return [200, { name: fields.name, status: 'approved' }]
                    },
                },
            })
            mountEditor()
            logic.actions.setMetricPrefill(PREFILL)
            logic.actions.setQueryInput('SELECT count() FROM events')

            logic.actions.saveAsMetricSubmit(fields)
            await expectLogic(logic).toFinishAllListeners()

            expect(createBody).toMatchObject({
                name: fields.name,
                description: fields.description,
                created_source: 'user',
            })
            expect(createBody?.display_name).toEqual(expectedOptionalFields.display_name)
            expect(createBody?.unit).toEqual(expectedOptionalFields.unit)
            expect(approvals).toEqual(1)
            expect(logic.values.metricPrefill).toBeNull()
        })

        const updateOpenMetric = (): void => {
            logic.actions.setEditingMetricName(PREFILL.name)
            logic.actions.updateEditingMetric()
        }

        it.each([
            ['saving a new metric', {}, (): void => logic.actions.saveAsMetricSubmit(PREFILL)],
            [
                'updating a metric on a direct connection',
                { connectionId: 'connection-1', sendRawQuery: true },
                updateOpenMetric,
            ],
            ['updating a metric on managed Trino', { executionTarget: 'managed_trino' as const }, updateOpenMetric],
        ])('leaves editor state out of the definition when %s', async (_case, engineFields, save) => {
            const definitions: Record<string, unknown>[] = []
            const recordDefinition: MockSignature = async ({ request }) => {
                definitions.push(((await request.json()) as Record<string, any>).definition)
                return [200, { name: PREFILL.name }]
            }
            useMocks({
                post: {
                    '/api/projects/:team_id/data_catalog/metrics/': recordDefinition,
                    '/api/projects/:team_id/data_catalog/metrics/:name/approve/': () => [200, {}],
                },
                patch: { '/api/projects/:team_id/data_catalog/metrics/:name/': recordDefinition },
            })
            mountEditor()
            router.actions.push(urls.sqlEditor())
            await expectLogic(logic).toDispatchActions(['createTab'])
            logic.actions.setQueryInput('SELECT count() FROM events')
            logic.actions.setSourceQuery({
                ...logic.values.sourceQuery,
                source: { ...logic.values.sourceQuery.source, variables: {}, filters: {}, ...engineFields },
            })

            save()
            await expectLogic(logic).toFinishAllListeners()

            expect(definitions).toEqual([
                { kind: NodeKind.HogQLQuery, query: 'SELECT count() FROM events', ...engineFields },
            ])
        })

        it('asks before it overwrites a taken name, and lands the overwrite as proposed', async () => {
            const createBodies: Record<string, any>[] = []
            let approvals = 0
            useMocks({
                post: {
                    '/api/projects/:team_id/data_catalog/metrics/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, any>
                        createBodies.push(body)
                        return body.overwrite
                            ? [201, { name: body.name }]
                            : [
                                  409,
                                  {
                                      type: 'invalid_request',
                                      code: 'metric_name_taken',
                                      detail: 'A metric with this name already exists.',
                                      extra: { existing_metric: { name: body.name, status: 'approved' } },
                                  },
                              ]
                    },
                    '/api/projects/:team_id/data_catalog/metrics/:name/approve/': () => {
                        approvals += 1
                        return [200, {}]
                    },
                },
            })
            const open = jest.spyOn(LemonDialog, 'open').mockImplementation(() => {})
            mountEditor()
            logic.actions.setQueryInput('SELECT 1;\nSELECT 2;\nSELECT 3')
            logic.actions.saveAsMetric()
            await expectLogic(logic).toFinishAllListeners()

            logic.actions.saveAsMetricSubmit(PREFILL, 'SELECT 2', false, true)
            await expectLogic(logic).toFinishAllListeners()

            expect(createBodies.map((body) => body.overwrite)).toEqual([false])
            expect(logic.values.saveAsMetricModal).not.toBeNull()
            // A click on Overwrite runs onClick, and the close that follows runs onAfterClose.
            const confirmDialog = open.mock.calls.at(-1)?.[0]
            confirmDialog?.primaryButton?.onClick?.({} as any)
            confirmDialog?.onAfterClose?.()
            await expectLogic(logic).toFinishAllListeners()

            expect(createBodies.map((body) => body.overwrite)).toEqual([false, true])
            expect(createBodies[1].definition.query).toEqual('SELECT 2')
            expect(approvals).toEqual(0)
            expect(logic.values.saveAsMetricModal).toBeNull()
            expect(router.values.location.pathname).toContain(urls.dataCatalogMetric(PREFILL.name))
            open.mockRestore()
        })

        it('refreshes the sidebar metric list after saving a metric', async () => {
            const savedMetrics: Record<string, any>[] = []
            useMocks({
                get: {
                    '/api/projects/:team_id/data_catalog/metrics/': () => [200, { results: savedMetrics, next: null }],
                },
                post: {
                    '/api/projects/:team_id/data_catalog/metrics/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, any>
                        savedMetrics.push({ name: body.name, definition_kind: NodeKind.HogQLQuery })
                        return [200, { name: body.name }]
                    },
                },
            })
            const catalogMetrics = metricsLogic()
            catalogMetrics.mount()
            await expectLogic(catalogMetrics, () => catalogMetrics.actions.loadMetrics()).toDispatchActions([
                'loadMetricsSuccess',
            ])
            mountEditor()
            logic.actions.setQueryInput('SELECT count() FROM events')

            logic.actions.saveAsMetricSubmit(PREFILL)
            await expectLogic(catalogMetrics).toDispatchActions(['loadMetricsSuccess'])

            expect(catalogMetrics.values.allMetrics.map((metric) => metric.name)).toEqual([PREFILL.name])
            catalogMetrics.unmount()
        })
    })

    describe('save dialog selection guard', () => {
        it('opens the view dialog without checking incremental materialization', async () => {
            const openForm = jest.spyOn(LemonDialog, 'openForm').mockImplementation(() => {})
            const checkIncremental = jest.fn(() => [500, { detail: 'Check unavailable' }])
            useMocks({
                post: {
                    '/api/environments/:team_id/warehouse_saved_queries/check_incremental/': checkIncremental,
                },
            })
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            logic.actions.setQueryInput('SELECT 1 AS value')

            await logic.asyncActions.saveAsView()

            expect(openForm).toHaveBeenCalledWith(expect.objectContaining({ title: 'Save as view' }))
            expect(checkIncremental).not.toHaveBeenCalled()
            openForm.mockRestore()
        })

        it.each([
            { source: { connectionId: 'source-id' }, reason: CONNECTION_SAVE_AS_VIEW_REASON },
            { source: { connectionId: 'source-id', sendRawQuery: true }, reason: CONNECTION_SAVE_AS_VIEW_REASON },
            { source: { executionTarget: 'managed_trino' as const, sendRawQuery: true }, reason: null },
            { source: {}, reason: null },
        ])('gates saving as a view on the query engine ($source)', async ({ source, reason }) => {
            const openForm = jest.spyOn(LemonDialog, 'openForm').mockImplementation(() => {})
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            logic.actions.setQueryInput('SELECT 1 AS value')
            logic.actions.setSourceQuery({
                ...logic.values.sourceQuery,
                source: { ...logic.values.sourceQuery.source, ...source },
            })

            await logic.asyncActions.saveAsView()

            expect(logic.values.saveAsViewDisabledReason).toEqual(reason)
            expect(openForm).toHaveBeenCalledTimes(reason ? 0 : 1)
            openForm.mockRestore()
        })

        // Monaco reports a non-empty selection after a double-click, which is the editor state
        // that let a single identifier reach the API as the query to save.
        function createEditorWithSelection(selected: string): any {
            return {
                ...createMockEditor(),
                getModel: () => ({ getValueInRange: () => selected }),
                getSelection: () => ({ isEmpty: () => false }),
            }
        }

        it.each([
            ['view', 'selection'],
            ['insight', 'selection'],
            ['view', 'cursor'],
            ['insight', 'cursor'],
        ])('preserves the %s save target through diff acceptance (%s)', async (target, mode) => {
            const openForm = jest.spyOn(LemonDialog, 'openForm').mockImplementation(() => {})
            const savedQueries: string[] = []
            useMocks({
                post: {
                    '/api/environments/:team_id/warehouse_saved_queries/': async ({ request }) => {
                        const body = (await request.json()) as { query: HogQLQuery }
                        savedQueries.push(body.query.query)
                        return [200, { ...MOCK_VIEW, ...body }]
                    },
                    '/api/environments/:team_id/insights/': async ({ request }) => {
                        const body = (await request.json()) as { query: DataVisualizationNode }
                        savedQueries.push(body.query.source.query)
                        return [200, { ...MOCK_INSIGHT, ...body }]
                    },
                },
            })
            const editor = {
                ...createMockEditor(),
                getModel: () => ({ getValueInRange: () => 'SELECT 2', getOffsetAt: () => 35 }),
                getSelection: jest.fn(() => ({ isEmpty: () => mode !== 'selection' })),
                getPosition: jest.fn(() => ({ lineNumber: 1, column: 36 })),
            }
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor })
            logic.mount()
            logic.actions.setQueryInput('SELECT 1 UNION ALL SELECT 2; SELECT 3')
            const dataLogic = dataNodeLogic({ key: logic.values.dataLogicKey, query: logic.values.sourceQuery.source })
            const unmountData = dataLogic.mount()
            logic.actions.reviewQuerySave((candidates) => {
                if (target === 'view') {
                    logic.actions.saveAsView(false, undefined, candidates)
                } else {
                    logic.actions.saveAsInsight(candidates)
                }
            })
            editor.getSelection.mockReturnValue({ isEmpty: () => true })
            editor.getPosition.mockReturnValue({ lineNumber: 1, column: 1 })
            editor.getModel = () => ({ getValueInRange: () => '', getOffsetAt: () => 0 })
            expect(openForm).not.toHaveBeenCalled()
            logic.actions.onAcceptSuggestedQueryInput()
            await expectLogic(logic).toFinishAllListeners()
            const form = openForm.mock.calls.at(-1)?.[0] as any
            expect(form.title).toBe(target === 'view' ? 'Save as view' : 'Save as new insight')
            await form.onSubmit({ ...form.initialValues, name: 'selected_query', viewName: 'selected_query' })
            await expectLogic(logic).toFinishAllListeners()
            expect(savedQueries).toEqual([mode === 'selection' ? 'SELECT 2' : 'SELECT 3'])
            unmountData()
            openForm.mockRestore()
        })

        it.each([
            ['view', (): void => logic.actions.saveAsView()],
            ['endpoint', (): void => logic.actions.saveAsEndpoint()],
        ])('refuses to save a selected identifier as a %s', async (_target, openDialog) => {
            const openForm = jest.spyOn(LemonDialog, 'openForm').mockImplementation(() => {})
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createEditorWithSelection('weekly_active_users'),
            })
            logic.mount()

            openDialog()
            await expectLogic(logic).toFinishAllListeners()

            const form = openForm.mock.calls.at(-1)?.[0] as any
            expect(form.errors.saveTarget(form.initialValues.saveTarget, form.initialValues)).toEqual(
                SELECTION_NOT_A_QUERY
            )
            openForm.mockRestore()
        })

        it('refuses to save a selected identifier as a metric', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createEditorWithSelection('weekly_active_users'),
            })
            logic.mount()

            logic.actions.saveAsMetric()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.saveAsMetricModal?.selectionProblem).toEqual(SELECTION_NOT_A_QUERY)
        })
    })

    describe('Update view', () => {
        it.each([false, true])(
            'saves the current SQL with matching result types only (latest run: %s)',
            async (latestRun) => {
                const updateBodies: Record<string, unknown>[] = []
                useMocks({
                    patch: {
                        '/api/environments/:team_id/warehouse_saved_queries/:id/': async ({ request }) => {
                            const body = (await request.json()) as Record<string, unknown>
                            updateBodies.push(body)
                            return [200, { ...MOCK_VIEW, query: body.query }]
                        },
                    },
                })
                logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
                logic.mount()
                logic.actions.createTab(MOCK_VIEW.query.query, MOCK_VIEW)
                await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
                logic.actions.setQueryInput('SELECT 2')
                logic.actions.setLastRunQuery({
                    ...logic.values.sourceQuery,
                    source: { ...logic.values.sourceQuery.source, query: latestRun ? 'SELECT 2' : 'SELECT 1' },
                })
                const dataLogic = dataNodeLogic({
                    key: logic.values.dataLogicKey,
                    query: logic.values.sourceQuery.source,
                    autoLoad: false,
                })
                dataLogic.mount()
                dataLogic.actions.loadDataSuccess({ results: [[1]], columns: ['value'], types: [['value', 'UInt8']] })
                logic.actions.updateEditingView()
                expect(logic.values.suggestionPayload).toBeNull()
                await expectLogic(logic).toDispatchActions(['updateViewSuccess']).toFinishAllListeners()
                expect(updateBodies).toHaveLength(1)
                expect(updateBodies[0]).toMatchObject({
                    query: { query: 'SELECT 2' },
                    types: latestRun ? [['value', 'UInt8']] : [],
                })
                dataLogic.unmount()
            }
        )

        it('treats an initialized empty variable map as the same query as the latest run', async () => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            logic.actions.createTab(MOCK_VIEW.query.query, MOCK_VIEW)
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            logic.actions.setLastRunQuery(logic.values.sourceQuery)
            logic.actions.setSourceQuery({
                ...logic.values.sourceQuery,
                source: { ...logic.values.sourceQuery.source, variables: {} },
            })
            expect(logic.values.isSourceQueryLastRun).toBe(true)
            expect(logic.values.hasEditorChanges).toBe(false)
            logic.actions.setSourceQuery({
                ...logic.values.sourceQuery,
                source: {
                    ...logic.values.sourceQuery.source,
                    variables: {
                        'example-variable': { variableId: 'example-variable', code_name: 'limit', value: 10 },
                    },
                },
            })
            expect(logic.values.isSourceQueryLastRun).toBe(false)
            expect(logic.values.hasEditorChanges).toBe(true)
        })

        it('treats changed filters as different from the latest run', async () => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            logic.actions.createTab(MOCK_VIEW.query.query, MOCK_VIEW)
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            logic.actions.setLastRunQuery(logic.values.sourceQuery)
            expect(logic.values.isSourceQueryLastRun).toBe(true)
            logic.actions.setSourceQuery({
                ...logic.values.sourceQuery,
                source: { ...logic.values.sourceQuery.source, filters: { dateRange: { date_from: '-30d' } } },
            })
            expect(logic.values.hasEditorChanges).toBe(true)
            expect(logic.values.isSourceQueryLastRun).toBe(false)
        })

        it('confirms a breaking column change and retries with an acknowledgement', async () => {
            const updateBodies: Record<string, any>[] = []
            useMocks({
                patch: {
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, any>
                        updateBodies.push(body)
                        if (!body.acknowledge_breaking_changes) {
                            return [
                                400,
                                {
                                    code: 'breaking_column_change',
                                    detail: 'This change removes columns that downstream views use.',
                                    extra: {
                                        removed_columns: ['legacy_value'],
                                        affected_views: ['weekly_summary'],
                                        affected_view_count: 1,
                                        has_hidden_affected_views: false,
                                    },
                                },
                            ]
                        }
                        return [200, MOCK_VIEW]
                    },
                },
            })
            const open = jest.spyOn(LemonDialog, 'open').mockImplementation((options) => {
                void options.primaryButton?.onClick?.({} as any)
            })
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.updateView({
                id: MOCK_VIEW.id,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 2' },
                types: [],
            })
            expect(logic.values.viewUpdateInProgress).toBe(true)
            await expectLogic(logic).toDispatchActions(['updateView', 'updateViewSuccess']).toFinishAllListeners()
            expect(logic.values.viewUpdateInProgress).toBe(false)

            expect(open).toHaveBeenCalledWith(
                expect.objectContaining({
                    title: 'Save breaking changes?',
                    primaryButton: expect.objectContaining({ children: 'Save anyway', status: 'danger' }),
                })
            )
            expect(updateBodies).toHaveLength(2)
            expect(updateBodies[0].acknowledge_breaking_changes).toBeUndefined()
            expect(updateBodies[1].acknowledge_breaking_changes).toBe(true)
            open.mockRestore()
        })

        it('keeps the editor locked until a breaking column change is canceled and reports the unsaved view', async () => {
            const updateBodies: Record<string, any>[] = []
            useMocks({
                patch: {
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': async ({ request }) => {
                        updateBodies.push((await request.json()) as Record<string, any>)
                        return [
                            400,
                            {
                                code: 'breaking_column_change',
                                detail: 'This change removes columns that downstream views use.',
                                extra: {
                                    removed_columns: ['legacy_value'],
                                    affected_views: ['weekly_summary'],
                                    affected_view_count: 1,
                                    has_hidden_affected_views: false,
                                },
                            },
                        ]
                    },
                },
            })
            let closeDialog: (() => void) | undefined
            let markDialogOpened!: () => void
            const dialogOpened = new Promise<void>((resolve) => {
                markDialogOpened = resolve
            })
            const open = jest.spyOn(LemonDialog, 'open').mockImplementation((options) => {
                closeDialog = options.onAfterClose
                markDialogOpened()
            })
            const toast = jest.spyOn(lemonToast, 'info').mockImplementation(() => 'x')
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.updateView({
                id: MOCK_VIEW.id,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 2' },
                types: [],
            })
            expect(logic.values.viewUpdateInProgress).toBe(true)
            await dialogOpened
            expect(logic.values.viewUpdateInProgress).toBe(true)
            closeDialog?.()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.viewUpdateInProgress).toBe(false)
            expect(updateBodies).toHaveLength(1)
            expect(toast).toHaveBeenCalledWith('View was not saved')
            open.mockRestore()
            toast.mockRestore()
        })

        it('advances the saved baseline after updating so reverting to the original query re-enables Update view', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            // Open the saved view (query "SELECT 1") into a tab — no changes to save yet.
            logic.actions.createTab(MOCK_VIEW.query.query, MOCK_VIEW)
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            expect(logic.values.changesToSave).toBe(false)

            // Editing the query surfaces changes to save.
            logic.actions.setQueryInput('SELECT 2')
            expect(logic.values.changesToSave).toBe(true)

            // A successful update must advance the baseline to the just-saved query.
            logic.actions.updateViewSuccess({
                id: MOCK_VIEW.id,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 2' },
                types: [],
            })
            await expectLogic(logic).toDispatchActions(['updateViewSuccess', 'updateTab']).toFinishAllListeners()
            expect(logic.values.editingView?.query?.query).toBe('SELECT 2')
            expect(logic.values.changesToSave).toBe(false)

            // Reverting to the original query is a real change again — the button stays enabled.
            logic.actions.setQueryInput(MOCK_VIEW.query.query)
            expect(logic.values.changesToSave).toBe(true)
        })

        it('re-bases the concurrency head to the server head after a successful update', async () => {
            // The server reports 'server-head' as its current activity-log head.
            serverViewHistoryId = 'server-head'
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            // Open the view with an out-of-date head to prove the update re-reads the server's head.
            logic.actions.createTab(MOCK_VIEW.query.query, { ...MOCK_VIEW, latest_history_id: 'stale-head' })
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            expect(logic.values.editingView?.latest_history_id).toBe('stale-head')

            logic.actions.setQueryInput('SELECT 2')
            logic.actions.updateView({
                id: MOCK_VIEW.id,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 2' },
                edited_history_id: 'server-head',
                types: [],
            })
            await expectLogic(logic).toDispatchActions(['updateView', 'updateViewSuccess']).toFinishAllListeners()

            // The baseline history is re-based to the server's current head, so the next save's
            // edited_history_id matches instead of tripping the "edited by another user" conflict.
            expect(logic.values.editingView?.latest_history_id).toBe('server-head')
            expect(logic.values.suggestionPayload).toBe(null)
        })

        it('does not flag a conflict when the cached head is stale but the server query is unchanged', async () => {
            // The server has a query-change head that the editor's cached head does not match —
            // but the server query still equals the baseline this edit started from, so no one
            // else actually changed the query. This must save cleanly, not raise a false conflict.
            serverViewHistoryId = 'server-head'
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.createTab(MOCK_VIEW.query.query, { ...MOCK_VIEW, latest_history_id: 'stale-head' })
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            logic.actions.setQueryInput('SELECT 2')
            logic.actions.updateView({
                id: MOCK_VIEW.id,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 2' },
                edited_history_id: 'stale-head',
                types: [],
            })
            await expectLogic(logic).toDispatchActions(['updateView', 'updateViewSuccess']).toFinishAllListeners()

            expect(logic.values.suggestionPayload).toBe(null)
        })

        it.each([
            ['view', 'Update view'],
            ['materialized', 'Update and re-materialize view'],
            ['insight', 'Update insight'],
            ['new', 'Save query'],
        ])('shows a save diff for %s without saving until accepted', async (kind, acceptText) => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            const savedQuery = kind === 'insight' ? MOCK_INSIGHT_QUERY.source.query : MOCK_VIEW.query.query
            logic.actions.createTab(
                savedQuery,
                kind === 'view' || kind === 'materialized'
                    ? { ...MOCK_VIEW, is_materialized: kind === 'materialized' }
                    : undefined,
                kind === 'insight' ? MOCK_INSIGHT : undefined
            )
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            logic.actions.setLastRunQuery({
                ...logic.values.sourceQuery,
                source: { ...logic.values.sourceQuery.source, query: savedQuery },
            })
            logic.actions.setQueryInput('SELECT 2')
            const save = jest.fn()
            logic.actions.reviewQuerySave(save)
            expect(logic.values.suggestionPayload).toMatchObject({
                originalValue: savedQuery,
                suggestedValue: 'SELECT 2',
                acceptText,
            })
            expect(save).not.toHaveBeenCalled()
            logic.actions.onRejectSuggestedQueryInput()
            expect(save).not.toHaveBeenCalled()
            expect(logic.values.queryInput).toBe('SELECT 2')
            logic.actions.reviewQuerySave(save)
            logic.actions.onAcceptSuggestedQueryInput()
            expect(save).toHaveBeenCalledTimes(1)
            expect(logic.values.suggestionPayload).toBeNull()
        })

        it.each([
            ['view', 'SELECT 2'],
            ['insight', 'SELECT 2'],
            ['view', ''],
        ])('shows unsaved %s edits %j against the saved query before discarding them', async (kind, editedQuery) => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            const savedQuery = kind === 'insight' ? MOCK_INSIGHT_QUERY.source.query : MOCK_VIEW.query.query
            logic.actions.createTab(
                savedQuery,
                kind === 'view' ? MOCK_VIEW : undefined,
                kind === 'insight' ? MOCK_INSIGHT : undefined
            )
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            logic.actions.setQueryInput(editedQuery)

            logic.actions.confirmDiscardChanges()
            expect(logic.values).toMatchObject({
                originalQueryInput: savedQuery,
                suggestedQueryInput: editedQuery,
                acceptText: 'Discard changes',
            })
            logic.actions.onRejectSuggestedQueryInput()
            expect(logic.values).toMatchObject({ queryInput: editedQuery, hasEditorChanges: true })

            logic.actions.reviewEditorChanges('edited_tag')
            logic.actions.onAcceptSuggestedQueryInput()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values).toMatchObject({
                queryInput: savedQuery,
                hasEditorChanges: false,
                suggestionPayload: null,
            })
        })

        it.each([
            [
                'only settings changed',
                (): void =>
                    logic.actions.setSourceQuery({
                        ...logic.values.sourceQuery,
                        source: {
                            ...logic.values.sourceQuery.source,
                            filters: { dateRange: { date_from: '-30d' } },
                        },
                    }),
            ],
            [
                'the diff is already open',
                (): void => {
                    logic.actions.setQueryInput('SELECT 2')
                    logic.actions.reviewEditorChanges('edited_tag')
                },
            ],
        ])('discards without opening a diff when %s', async (_case, makeEdit) => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            logic.actions.createTab(MOCK_VIEW.query.query, MOCK_VIEW)
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            makeEdit()
            expect(logic.values.hasEditorChanges).toBe(true)

            logic.actions.confirmDiscardChanges()
            expect(logic.values).toMatchObject({
                queryInput: MOCK_VIEW.query.query,
                hasEditorChanges: false,
                suggestionPayload: null,
            })
        })

        it('updateEditingView builds the update from the open view, the edit and the last run', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                mode: SQLEditorMode.Embedded,
            })
            logic.mount()

            logic.actions.editView(MOCK_VIEW.query.query, { ...MOCK_VIEW, is_materialized: true })
            await expectLogic(logic).toDispatchActions(['editView', 'createTab', 'updateTab'])
            logic.actions.setQueryInput('SELECT 2')
            logic.actions.setLastRunQuery({
                ...logic.values.sourceQuery,
                source: { ...logic.values.sourceQuery.source, query: 'SELECT 2' },
            })

            // The data node is mounted by the editor's visualization in the app, and not reachable from a host.
            const editorDataNodeLogic = dataNodeLogic({
                key: logic.values.dataLogicKey,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 2' },
                autoLoad: false,
            })
            editorDataNodeLogic.mount()
            editorDataNodeLogic.actions.loadDataSuccess({ results: [], types: [['two', 'UInt8']] } as any)

            logic.actions.updateEditingView()
            await expectLogic(logic)
                .toDispatchActions([
                    'updateEditingView',
                    (action) =>
                        action.type === logic.actionTypes.updateView &&
                        action.payload.view.id === MOCK_VIEW.id &&
                        action.payload.view.query.query === 'SELECT 2' &&
                        action.payload.view.shouldRematerialize === true &&
                        JSON.stringify(action.payload.view.types) === JSON.stringify([['two', 'UInt8']]),
                ])
                .toFinishAllListeners()
            editorDataNodeLogic.unmount()
        })
    })

    describe('inline insight metadata editing', () => {
        async function loadInsight(): Promise<void> {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            router.actions.push(urls.sqlEditor(), { open_insight: MOCK_INSIGHT_SHORT_ID })
            await expectLogic(logic)
                .toDispatchActions(['editInsight', 'createTab', 'updateTab'])
                .toMatchValues({ editingInsight: partial({ short_id: MOCK_INSIGHT_SHORT_ID }) })

            // Mirror what BindLogic does in production so updateInsightButtonEnabled has the saved query
            const visualizationLogic = dataVisualizationLogic({
                key: logic.values.dataLogicKey,
                query: MOCK_INSIGHT_QUERY,
                dataNodeCollectionId: logic.values.dataLogicKey,
            })
            visualizationLogic.mount()
        }

        it('seeds the active tab with the insight name and description on load', async () => {
            await loadInsight()

            expect(logic.values.activeTab?.name).toEqual(MOCK_INSIGHT.name)
            expect(logic.values.activeTab?.description).toEqual(MOCK_INSIGHT.description)
            expect(editorRootLogic!.values.updateInsightButtonEnabled).toEqual(false)
        })

        it('preserves an empty insight name instead of falling back to NEW_QUERY', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            const insightWithEmptyName = { ...MOCK_INSIGHT, name: '' } as InsightModel
            logic.actions.createTab(MOCK_INSIGHT_QUERY.source.query, undefined, insightWithEmptyName)
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            expect(logic.values.activeTab?.name).toEqual('')
        })

        it.each([
            ['name', 'setEditingInsightName' as const, 'Renamed Insight'],
            ['description', 'setEditingInsightDescription' as const, 'A new description'],
        ])(
            'treats an inline %s edit as a pending change that enables Update insight',
            async (field, action, newValue) => {
                await loadInsight()

                logic.actions[action](newValue)

                expect(logic.values.activeTab?.[field as 'name' | 'description']).toEqual(newValue)
                expect(editorRootLogic!.values.updateInsightButtonEnabled).toEqual(true)
                expect(editorRootLogic!.values.titleSectionProps).toMatchObject({
                    [field]: newValue,
                })
            }
        )

        it('discards pending name and description edits when the insight is closed', async () => {
            await loadInsight()

            logic.actions.setEditingInsightName('Renamed Insight')
            logic.actions.setEditingInsightDescription('A new description')
            logic.actions.closeEditingObject()

            await expectLogic(logic).toDispatchActions(['closeEditingObject', 'updateTab']).toMatchValues({
                editingInsight: null,
            })

            expect(logic.values.activeTab?.name).toEqual('Untitled')
            expect(logic.values.activeTab?.description).toEqual('')
        })
    })

    describe('activeTabMatchesUrlTarget', () => {
        it.each([
            [
                'insight tab vs matching insight target',
                { name: 'Insight', insight: MOCK_INSIGHT },
                { insightShortId: MOCK_INSIGHT_SHORT_ID },
                true,
            ],
            ['view tab vs matching view target', { name: 'View', view: MOCK_VIEW }, { viewId: MOCK_VIEW.id }, true],
            [
                'draft tab vs matching draft target',
                { name: 'Draft', draft: MOCK_DRAFT },
                { draftId: MOCK_DRAFT.id },
                true,
            ],
            ['plain tab vs empty target', { name: 'Untitled' }, {}, true],
            ['plain tab vs insight target', { name: 'Untitled' }, { insightShortId: MOCK_INSIGHT_SHORT_ID }, false],
            ['plain tab vs view target', { name: 'Untitled' }, { viewId: MOCK_VIEW.id }, false],
            ['plain tab vs draft target', { name: 'Untitled' }, { draftId: MOCK_DRAFT.id }, false],
        ])('%s', (_, tab, target, expected) => {
            expect(
                activeTabMatchesUrlTarget(
                    {
                        uri: createMockMonaco().Uri.parse('tab-1'),
                        ...tab,
                    },
                    target
                )
            ).toEqual(expected)
        })
    })

    describe('open_view behavior', () => {
        it.each([undefined, { dateRange: { date_from: '-30d' } }])(
            'restores saved view filters and the requested output tab with URL overrides %s',
            async (filters) => {
                const savedFilters = { dateRange: { date_from: '-7d' } }
                useMocks({
                    get: {
                        '/api/:scope/:team_id/warehouse_saved_queries/:id/': [
                            200,
                            {
                                ...MOCK_VIEW,
                                query: { ...MOCK_VIEW.query, filters: savedFilters },
                            },
                        ],
                    },
                })
                logic = sqlEditorLogic({
                    tabId: TAB_ID,
                    monaco: createMockMonaco(),
                    editor: createMockEditor(),
                })
                logic.mount()

                router.actions.push(
                    urls.sqlEditor(),
                    { open_view: MOCK_VIEW.id },
                    { output_tab: OutputTab.Results, ...(filters ? { filters } : {}) }
                )

                await expectLogic(logic)
                    .toDispatchActions(['setViewLoading', 'createTab', 'updateTab'])
                    .toMatchValues({
                        editingView: partial({
                            id: MOCK_VIEW.id,
                        }),
                        outputActiveTab: OutputTab.Results,
                    })
                    .toFinishAllListeners()
                expect(logic.values.sourceQuery.source.filters).toEqual(filters ?? savedFilters)
                expect(logic.values.hasEditorChanges).toBe(!!filters)
            }
        )

        it('preserves view details when a metadata list refresh updates the active tab', async () => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()
            const columns = [{ name: 'count', type: 'integer', hogql_value: 'count', schema_valid: true }]
            logic.actions.createTab('SELECT 1', { ...MOCK_VIEW, columns })
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            await expectLogic(logic, () =>
                dataWarehouseViewsLogic.actions.loadDataWarehouseSavedQueriesSuccess([
                    {
                        id: MOCK_VIEW.id,
                        name: MOCK_VIEW.name,
                        latest_error: null,
                        managed_viewset_kind: null,
                        is_materialized: true,
                    },
                ])
            ).toDispatchActions(['updateTab'])

            expect(logic.values.activeTab?.view).toMatchObject({
                query: MOCK_VIEW.query,
                columns,
                is_materialized: true,
            })
        })

        it('switches the active tab into the created view immediately after create success', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            logic.actions.createTab('SELECT 1')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            logic.actions.createDataWarehouseSavedQuerySuccess(
                [
                    {
                        id: 'created-view-id',
                        columns: [],
                        name: 'Created view',
                        query: {
                            kind: NodeKind.HogQLQuery,
                            query: 'SELECT 1',
                        },
                        is_materialized: false,
                        latest_history_id: null,
                        sync_frequency: null,
                        status: null,
                        last_run_at: null,
                        latest_error: null,
                    } as any,
                ],
                {
                    name: 'Created view',
                    query: {
                        kind: NodeKind.HogQLQuery,
                        query: 'SELECT 1',
                    },
                    types: [],
                }
            )

            await expectLogic(logic)
                .toDispatchActions(['createDataWarehouseSavedQuerySuccess', 'updateTab'])
                .toMatchValues({
                    editingView: partial({
                        id: 'created-view-id',
                        columns: [],
                        name: 'Created view',
                    }),
                })

            expect(editorRootLogic.values.titleSectionProps).toMatchObject({
                name: 'Created view',
            })
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(router.values.hashParams.view).toEqual('created-view-id')
        })

        it('keeps the results tab when opening a view directly', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.editView(MOCK_VIEW.query.query, MOCK_VIEW)

            await expectLogic(logic)
                .toDispatchActions(['createTab', 'updateTab'])
                .toMatchValues({
                    editingView: partial({
                        id: MOCK_VIEW.id,
                    }),
                    outputActiveTab: OutputTab.Results,
                })
        })
    })

    describe('output tab hash parameter', () => {
        it('restores the selected output tab from the hash', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, {
                q: 'SELECT 1',
                output_tab: OutputTab.Visualization,
            })

            await expectLogic(logic).toDispatchActions(['setActiveTab', 'createTab', 'updateTab']).toMatchValues({
                outputActiveTab: OutputTab.Visualization,
            })

            await runDebouncedAction(() => logic.actions.setQueryInput('SELECT 2'))

            expect(router.values.hashParams.q).toEqual('SELECT 2')
            expect(router.values.hashParams.output_tab).toEqual(OutputTab.Visualization)
        })

        it('replaces the hash output tab when the selected tab changes', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.createTab('SELECT 1')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            logic.actions.setActiveTab(OutputTab.Visualization)
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(router.values.hashParams.q).toEqual('SELECT 1')
            expect(router.values.hashParams.output_tab).toEqual(OutputTab.Visualization)
        })

        it('uses both as the hash output tab when split view is selected', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.createTab('SELECT 1')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            logic.actions.setActiveTab(OutputTab.Both)
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(router.values.hashParams.q).toEqual('SELECT 1')
            expect(router.values.hashParams.output_tab).toEqual(OutputTab.Both)
        })

        it('coerces a numeric query hash param to a string instead of crashing splitQueryRanges', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            // kea-router decodes `q=42` back to the number 42, which used to reach queryInput unchanged
            router.actions.push(urls.sqlEditor(), undefined, { q: 42 })

            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            expect(logic.values.queryInput).toEqual('42')
            // Reading splitQueryRanges threw "e.trim is not a function" when queryInput was the number 42
            expect(() => logic.values.splitQueryRanges).not.toThrow()
            expect(logic.values.splitQueryRanges).toHaveLength(1)
        })
    })

    describe('BI redirects', () => {
        const eventField: BIField = {
            id: 'warehouse:events:event',
            name: 'event',
            expression: 'event',
            type: 'string',
            source: { table: 'events' },
        }
        const config: BIConfig = {
            source: { table: 'events' },
            chartType: ChartDisplayType.ActionsBar,
            rows: [eventField],
            columns: [],
            values: [],
            filters: [{ field: eventField, operator: 'equals', value: 'signup' }],
            limit: 1000,
            sort: null,
        }
        it('opens a saved BI insight without rollout flags', async () => {
            const getInsight = jest.spyOn(insightsApi, 'getByShortId').mockResolvedValue({
                ...MOCK_INSIGHT,
                query: {
                    ...buildBIQuery(config)!.node,
                    kind: NodeKind.BIVisualizationNode,
                    config,
                } as BIVisualizationNode,
            })
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            await expectLogic(logic, () =>
                router.actions.push(urls.sqlEditor({ insightShortId: MOCK_INSIGHT_SHORT_ID }))
            ).toFinishAllListeners()
            expect(router.values.location.pathname).toBe(
                `/project/${MOCK_DEFAULT_TEAM.id}${urls.businessIntelligence()}`
            )
            getInsight.mockRestore()
        })

        it('redirects bookmarked SQL editor BI links with their query state', () => {
            logic = sqlEditorLogic({ tabId: TAB_ID })
            logic.mount()
            router.actions.push(
                urls.sqlEditor(),
                { open_view: MOCK_VIEW.id },
                {
                    q: 'SELECT event FROM events',
                    mode: BIEditorView.BI,
                    bi: config,
                }
            )
            expect(router.values.location.pathname).toBe(
                `/project/${MOCK_DEFAULT_TEAM.id}${urls.businessIntelligence()}`
            )
            expect(router.values.searchParams.open_view).toBe(MOCK_VIEW.id)
            expect(router.values.hashParams.q).toBe('SELECT event FROM events')
            expect(router.values.hashParams.bi).toMatchObject(config)
        })
    })

    describe('source URL parameter', () => {
        it('remembers endpoint source when URL sync removes search params', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), { source: 'endpoint' }, { q: 'SELECT 1' })

            await expectLogic(logic).toDispatchActions(['setEditorSource', 'createTab', 'updateTab'])

            await runDebouncedAction(() => logic.actions.setQueryInput('SELECT 2'))

            expect(router.values.searchParams.source).toBeUndefined()
            expect(router.values.hashParams.q).toEqual('SELECT 2')
            expect(logic.values.editorSource).toEqual('endpoint')
        })

        it('shows back button to endpoints when endpoint source is active', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            router.actions.push(urls.sqlEditor(), { source: 'endpoint' })

            await expectLogic(logic).toDispatchActions(['setEditorSource', 'createTab', 'updateTab'])

            expect(editorRootLogic.values.titleSectionProps.forceBackTo).toEqual({
                key: 'endpoints',
                name: 'Endpoints',
                path: urls.endpoints(),
                iconType: 'endpoints',
            })
        })

        it('remembers view source when URL sync removes search params', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), { source: 'view' }, { q: 'SELECT 1' })

            await expectLogic(logic).toDispatchActions(['setEditorSource', 'createTab', 'updateTab'])

            await runDebouncedAction(() => logic.actions.setQueryInput('SELECT 2'))

            expect(router.values.searchParams.source).toBeUndefined()
            expect(router.values.hashParams.q).toEqual('SELECT 2')
            expect(logic.values.editorSource).toEqual('view')
        })

        it('shows back button to models when view source is active', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
            editorRootLogic.mount()

            router.actions.push(urls.sqlEditor(), { source: 'view' })

            await expectLogic(logic).toDispatchActions(['setEditorSource', 'createTab', 'updateTab'])

            expect(editorRootLogic.values.titleSectionProps.forceBackTo).toEqual({
                key: 'DataCatalogTables',
                name: 'Tables & views',
                path: urls.dataCatalog('tables'),
                iconType: 'sql_editor',
            })
        })

        it('ignores the legacy top-level connectionId when selecting the active connection', () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.setSourceQuery({
                kind: NodeKind.DataVisualizationNode,
                connectionId: 'conn-123',
                source: {
                    kind: NodeKind.HogQLQuery,
                    query: 'SELECT 1',
                    connectionId: undefined,
                },
            } as DataVisualizationNode & { connectionId?: string })

            expect(logic.values.selectedConnectionId).toBeUndefined()
        })

        it('reads connection id from hash and keeps it in URL sync', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', c: 'conn-123' })

            await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])

            expect(logic.values.sourceQuery.source.connectionId).toEqual('conn-123')
            expect(router.values.hashParams.c).toEqual('conn-123')

            await runDebouncedAction(() => logic.actions.setQueryInput('SELECT 2'))

            expect(router.values.hashParams.q).toEqual('SELECT 2')
            expect(router.values.hashParams.c).toEqual('conn-123')
        })

        it.each([
            [OrganizationMembershipLevel.Member, true],
            [OrganizationMembershipLevel.Admin, true],
            [OrganizationMembershipLevel.Owner, true],
        ])('switches hosted execution for role %s with raw mode %s', async (membershipLevel, rawMode) => {
            organizationLogic.actions.loadCurrentOrganizationSuccess({
                ...MOCK_DEFAULT_ORGANIZATION,
                membership_level: membershipLevel,
            })
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT event FROM events', c: 'conn-123', raw: '1' })
            await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])
            const query = logic.values.queryInput
            logic.actions.setLastRunQuery({
                ...logic.values.sourceQuery,
                source: { ...logic.values.sourceQuery.source, query: query ?? '' },
            })
            expect(logic.values.isSourceQueryLastRun).toEqual(true)
            logic.actions.setExecutionTarget('managed_trino')
            expect(logic.values.isSourceQueryLastRun).toEqual(false)
            expect(logic.values.sourceQuery.source).toMatchObject({ query, executionTarget: 'managed_trino' })
            expect(logic.values.sourceQuery.source.connectionId).toBeUndefined()
            expect(logic.values.sendRawQueryEnabled).toEqual(rawMode)
            expect(String(router.values.hashParams.raw ?? '')).toEqual(rawMode ? '1' : '')
            expect(router.values.hashParams.engine).toEqual('managed_trino')
            expect(router.values.hashParams.c).toBeUndefined()
            expect(databaseTableListLogic.findMounted()?.values.connectionId).toEqual(MANAGED_TRINO_SCHEMA_SCOPE)
            await runDebouncedAction(() => logic.actions.setQueryInput('SELECT count() FROM events'))
            expect(router.values.hashParams.engine).toEqual('managed_trino')
            expect(logic.values.sendRawQueryEnabled).toEqual(rawMode)
            logic.actions.setSendRawQuery(false)
            await runDebouncedAction(() => logic.actions.setQueryInput('SELECT 1'))
            expect(logic.values.sendRawQueryEnabled).toEqual(false)
            expect(router.values.hashParams.raw).toBeUndefined()
            logic.actions.setExecutionTarget(undefined)
            expect(logic.values.sourceQuery.source.query).toEqual('SELECT 1')
            expect(logic.values.sourceQuery.source.sendRawQuery).toBeUndefined()
            expect(router.values.hashParams.engine).toBeUndefined()
            expect(databaseTableListLogic.findMounted()?.values.connectionId).toBeNull()
        })

        it.each([false, true])('restores the hosted target and raw mode %s from the URL', async (sendRawQuery) => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            router.actions.push(urls.sqlEditor({ query: 'SELECT 1', executionTarget: 'managed_trino', sendRawQuery }))
            await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])
            expect(logic.values.sourceQuery.source.executionTarget).toEqual('managed_trino')
            expect(logic.values.sendRawQueryEnabled).toEqual(sendRawQuery)
            expect(databaseTableListLogic.findMounted()?.values.connectionId).toEqual(MANAGED_TRINO_SCHEMA_SCOPE)
        })

        it.each([{ c: 'conn-123' }, { engine: 'managed_trino' }])(
            'reads raw mode from $c $engine and keeps it in URL sync',
            async (target) => {
                logic = sqlEditorLogic({
                    tabId: TAB_ID,
                    monaco: createMockMonaco(),
                    editor: createMockEditor(),
                })
                logic.mount()

                router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', ...target, raw: '1' })

                await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])

                expect(logic.values.sourceQuery.source.connectionId).toEqual(target.c)
                expect(logic.values.sendRawQueryEnabled).toEqual(true)
                expect(String(router.values.hashParams.raw)).toEqual('1')

                await runDebouncedAction(() => logic.actions.setQueryInput('SELECT 2'))

                expect(router.values.hashParams.q).toEqual('SELECT 2')
                expect(router.values.hashParams.c).toEqual(target.c)
                expect(router.values.hashParams.engine).toEqual(target.engine)
                expect(String(router.values.hashParams.raw)).toEqual('1')
            }
        )

        it('ignores send raw query from hash for PostHog warehouse', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', raw: '1' })

            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            expect(logic.values.sourceQuery.source.connectionId).toBeUndefined()
            expect(logic.values.sendRawQueryEnabled).toEqual(false)
            expect(logic.values.sourceQuery.source.sendRawQuery).toBeUndefined()
        })

        it.each([{ c: 'conn-123' }, { engine: 'managed_trino' }])(
            'keeps raw mode enabled after toggling for $c $engine',
            async (target) => {
                logic = sqlEditorLogic({
                    tabId: TAB_ID,
                    monaco: createMockMonaco(),
                    editor: createMockEditor(),
                })
                logic.mount()

                router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', ...target })

                await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])

                logic.actions.setSendRawQuery(true)
                await new Promise((resolve) => setTimeout(resolve, 0))

                expect(logic.values.sendRawQueryEnabled).toEqual(true)
                expect(logic.values.sourceQuery.source.connectionId).toEqual(target.c)
                expect(String(router.values.hashParams.raw)).toEqual('1')
            }
        )

        it.each([
            {
                label: 'managed warehouse',
                connection: {
                    id: 'managed-conn-1',
                    prefix: MANAGED_WAREHOUSE_SOURCE_PREFIX,
                    engine: 'duckdb',
                    source_type: 'Postgres',
                    access_method: 'direct',
                    supports_hogql: true,
                    is_builtin_managed_warehouse: false,
                },
                source: {
                    id: 'managed-conn-1',
                    source_id: 'src-managed-1',
                    prefix: MANAGED_WAREHOUSE_SOURCE_PREFIX,
                    source_type: 'Postgres',
                    access_method: 'direct',
                    engine: 'duckdb',
                } as any,
                query: 'SELECT * FROM managed_warehouse.events',
            },
            {
                label: 'Trino',
                connection: {
                    id: 'trino-conn-1',
                    prefix: 'trino',
                    // The serializer reports no engine for Trino connections in production.
                    engine: null,
                    source_type: 'Trino',
                    access_method: 'direct',
                    supports_hogql: true,
                    is_builtin_managed_warehouse: false,
                },
                source: {
                    id: 'trino-conn-1',
                    source_id: 'src-trino-1',
                    prefix: 'trino',
                    source_type: 'Trino',
                    access_method: 'direct',
                    engine: 'trino',
                } as any,
                query: 'SELECT * FROM orders',
            },
        ])('defaults to raw SQL mode for $label connections', async ({ connection, source, query }) => {
            useMocks({
                get: {
                    '/api/projects/:team_id/external_data_sources/connections/': [200, [connection]],
                    '/api/environments/:team_id/external_data_sources/': [
                        200,
                        {
                            results: [source],
                        },
                    ],
                },
            })
            logic = sqlEditorLogic({
                tabId: TAB_ID,
            })
            logic.mount()

            router.actions.push(urls.sqlEditor({ query, connectionId: connection.id }))

            await expectLogic(logic).toDispatchActions(['setSendRawQuery'])

            // Connection options can arrive before Monaco, while the URL query is still pending.
            expect(router.values.searchParams.open_query).toEqual(query)
            sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab']).toFinishAllListeners()

            expect(logic.values.queryInput).toEqual(query)
            expect(logic.values.selectedConnectionSupportsHogQL).toEqual(true)
            expect(logic.values.sourceQuery.source.sendRawQuery).toEqual(true)
            expect(logic.values.sendRawQueryEnabled).toEqual(true)

            router.actions.push(
                urls.sqlEditor({
                    query,
                    connectionId: connection.id,
                })
            )

            await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])

            expect(logic.values.sourceQuery.source.sendRawQuery).toEqual(true)
            expect(logic.values.sendRawQueryEnabled).toEqual(true)
            expect(String(router.values.hashParams.raw)).toEqual('1')

            logic.actions.setSendRawQuery(false)

            expect(logic.values.sendRawQueryEnabled).toEqual(false)
        })

        it('does not force raw SQL mode for a user-managed Postgres direct connection', async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/external_data_sources/connections/': [
                        200,
                        [
                            {
                                id: 'user-conn-1',
                                prefix: 'my_postgres',
                                engine: 'postgres',
                                source_type: 'Postgres',
                                access_method: 'direct',
                                supports_hogql: true,
                                is_builtin_managed_warehouse: false,
                            },
                        ],
                    ],
                    '/api/environments/:team_id/external_data_sources/': [
                        200,
                        {
                            results: [
                                {
                                    id: 'user-conn-1',
                                    source_id: 'src-user-1',
                                    prefix: 'my_postgres',
                                    source_type: 'Postgres',
                                    access_method: 'direct',
                                    engine: 'postgres',
                                } as any,
                            ],
                        },
                    ],
                },
            })
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', c: 'user-conn-1' })

            await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])

            expect(logic.values.selectedConnectionSupportsHogQL).toEqual(true)
            expect(logic.values.sourceQuery.source.sendRawQuery).toBeUndefined()
            expect(logic.values.sendRawQueryEnabled).toEqual(false)
        })

        it.each([true, false])('handles a raw-only connection with allowRawSql=%s', async (allowRawSql) => {
            useMocks({
                get: {
                    '/api/projects/:team_id/external_data_sources/connections/': [
                        200,
                        [
                            {
                                id: 'raw-conn-1',
                                prefix: 'mssql',
                                engine: null,
                                source_type: 'MSSQL',
                                access_method: 'direct',
                                supports_hogql: false,
                                is_builtin_managed_warehouse: false,
                            },
                        ],
                    ],
                },
            })
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                allowRawSql,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            // No connection selector mounted here — selecting a connection must load the
            // capability data by itself (embedded editors, URL restores).
            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', c: 'raw-conn-1' })

            await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])
            await expectLogic(connectionSelectorLogic()).toFinishAllListeners()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.selectedConnectionSupportsHogQL).toEqual(false)
            expect(logic.values.sourceQuery.source.sendRawQuery).toEqual(allowRawSql ? true : undefined)
            expect(logic.values.sendRawQueryEnabled).toEqual(allowRawSql)
            expect(router.values.hashParams.raw).toEqual(allowRawSql ? 1 : undefined)
        })

        it('keeps raw SQL disabled across bindings and source changes for the same tab', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()
            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', c: 'conn-123', raw: '1' })
            await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])

            const restrictedBinding = sqlEditorLogic({ tabId: TAB_ID, allowRawSql: false })
            const unmountRestrictedBinding = restrictedBinding.mount()
            const binding = sqlEditorLogic({ tabId: TAB_ID, allowRawSql: undefined })
            const unmountBinding = binding.mount()
            try {
                expect(binding.values.rawSqlAllowed).toBe(false)
                binding.actions.setSendRawQuery(true)
                binding.actions.setExecutionTarget('managed_trino')
                expect(binding.values.sourceQuery.source.executionTarget).toBeUndefined()

                binding.actions.setSourceQuery({
                    ...binding.values.sourceQuery,
                    source: {
                        ...binding.values.sourceQuery.source,
                        connectionId: 'conn-456',
                        sendRawQuery: true,
                    },
                })
                await expectLogic(binding).toFinishAllListeners()

                expect(binding.values.sourceQuery.source.connectionId).toBe('conn-456')
                expect(binding.values.sourceQuery.source.sendRawQuery).toBeUndefined()
                expect(binding.values.activeTab?.sourceQuery?.source.sendRawQuery).toBeUndefined()
                expect(binding.values.sendRawQueryEnabled).toBe(false)
            } finally {
                unmountBinding()
                unmountRestrictedBinding()
            }
        })

        it('strips legacy top-level connection ids when source query changes', async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1' })

            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            const sourceQueryWithLegacyConnectionId = {
                ...logic.values.sourceQuery,
                connectionId: 'legacy-conn-123',
                source: {
                    ...logic.values.sourceQuery.source,
                    connectionId: 'conn-123',
                    sendRawQuery: true,
                },
            } as DataVisualizationNode & { connectionId?: string }

            logic.actions.setSourceQuery(sourceQueryWithLegacyConnectionId as DataVisualizationNode)
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect('connectionId' in logic.values.sourceQuery).toEqual(false)
            expect(logic.values.sourceQuery.source.connectionId).toEqual('conn-123')
            expect(logic.values.sourceQuery.source.sendRawQuery).toEqual(true)
            expect(logic.values.activeTab?.sourceQuery).not.toBeUndefined()
            expect(
                logic.values.activeTab?.sourceQuery ? 'connectionId' in logic.values.activeTab.sourceQuery : false
            ).toEqual(false)
        })

        it("doesn't enable send raw query for PostHog warehouse", async () => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1' })

            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            logic.actions.setSendRawQuery(true)
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(logic.values.sendRawQueryEnabled).toEqual(false)
            expect(logic.values.sourceQuery.source.sendRawQuery).toBeUndefined()
            expect(router.values.hashParams.raw).toBeUndefined()
        })

        it('loads the scoped schema only once when a connection id is present in the hash', async () => {
            const performQuerySpy = jest
                .spyOn(queryRunner, 'performQuery')
                .mockResolvedValue({ tables: {}, joins: [] } as never)

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', c: 'conn-123' })

            await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(performQuerySpy).toHaveBeenCalledTimes(1)
            expect(performQuerySpy.mock.calls[0][0]).toMatchObject({ connectionId: 'conn-123' })
            expect(databaseLogic.values.connectionId).toEqual('conn-123')

            performQuerySpy.mockRestore()
        })

        it('hands the shared schema catalog back unscoped when a connected editor unmounts', async () => {
            const performQuerySpy = jest
                .spyOn(queryRunner, 'performQuery')
                .mockResolvedValue({ tables: {}, joins: [] } as never)

            const editorLogic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            editorLogic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', c: 'conn-123' })
            await expectLogic(editorLogic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])
            await new Promise((resolve) => setTimeout(resolve, 0))
            expect(databaseLogic.values.connectionId).toEqual('conn-123')

            // databaseTableListLogic outlives the editor, so leaving it scoped hides everything the
            // project owns (self-managed sources, views) from every other page that reads it.
            performQuerySpy.mockClear()
            editorLogic.unmount()
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(databaseLogic.values.connectionId).toBeNull()
            expect(performQuerySpy).toHaveBeenCalledTimes(1)
            expect(performQuerySpy.mock.calls[0][0]).toMatchObject({ connectionId: undefined })

            performQuerySpy.mockRestore()
        })

        it('keeps the catalog scoped while another editor on the same connection is still mounted', async () => {
            const performQuerySpy = jest
                .spyOn(queryRunner, 'performQuery')
                .mockResolvedValue({ tables: {}, joins: [] } as never)

            // Notebooks, metrics and endpoints each mount their own embedded editor, so two can sit
            // on the same connection at once.
            const firstEditor = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            const secondEditor = sqlEditorLogic({
                tabId: `${TAB_ID}-second`,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            firstEditor.mount()
            secondEditor.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', c: 'conn-123' })
            await expectLogic(firstEditor).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])
            await new Promise((resolve) => setTimeout(resolve, 0))
            expect(databaseLogic.values.connectionId).toEqual('conn-123')
            expect(secondEditor.values.selectedConnectionId).toEqual('conn-123')

            // Closing one must not yank the scope away from the other: it would keep running with
            // the project catalog and never rescope, since its own connection never changed.
            performQuerySpy.mockClear()
            firstEditor.unmount()
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(databaseLogic.values.connectionId).toEqual('conn-123')
            expect(performQuerySpy).not.toHaveBeenCalled()

            secondEditor.unmount()
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(databaseLogic.values.connectionId).toBeNull()
            expect(performQuerySpy.mock.calls[0][0]).toMatchObject({ connectionId: undefined })

            performQuerySpy.mockRestore()
        })

        it('resets stale database connection state when reopening the editor without a connection in the url', async () => {
            const performQuerySpy = jest
                .spyOn(queryRunner, 'performQuery')
                .mockResolvedValue({ tables: {}, joins: [] } as never)

            databaseLogic.actions.setConnection('conn-123')
            await databaseLogic.asyncActions.loadDatabase()
            performQuerySpy.mockClear()
            window.history.replaceState({}, '', urls.sqlEditor())

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(logic.values.selectedConnectionId).toBeUndefined()
            expect(databaseLogic.values.connectionId).toBeNull()
            expect(performQuerySpy).toHaveBeenCalledTimes(1)
            expect(performQuerySpy.mock.calls[0][0]).toMatchObject({ connectionId: undefined })

            performQuerySpy.mockRestore()
        })

        it.each([{ c: 'conn-123' }, { engine: 'managed_trino' }])(
            'passes raw mode when running against $c $engine',
            async (target) => {
                const performQuerySpy = jest
                    .spyOn(queryRunner, 'performQuery')
                    .mockResolvedValue({ results: [], columns: [], types: [] } as never)

                logic = sqlEditorLogic({
                    tabId: TAB_ID,
                    monaco: createMockMonaco(),
                    editor: createMockEditor(),
                })
                logic.mount()

                router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1', ...target })

                await expectLogic(logic).toDispatchActions(['setSourceQuery', 'createTab', 'updateTab'])
                await new Promise((resolve) => setTimeout(resolve, 0))

                performQuerySpy.mockClear()

                logic.actions.setSourceQuery({
                    ...logic.values.sourceQuery,
                    source: {
                        ...logic.values.sourceQuery.source,
                        sendRawQuery: true,
                    },
                })

                expect(logic.values.sourceQuery.source.sendRawQuery).toEqual(true)

                logic.actions.runQuery()
                await new Promise((resolve) => setTimeout(resolve, 0))

                expect(performQuerySpy).toHaveBeenCalled()
                expect(performQuerySpy.mock.calls[0][0]).toMatchObject({
                    kind: NodeKind.HogQLQuery,
                    query: 'SELECT 1',
                    connectionId: target.c,
                    executionTarget: target.engine,
                    sendRawQuery: true,
                })

                performQuerySpy.mockRestore()
            }
        )

        it("doesn't pass sendRawQuery when running against PostHog warehouse", async () => {
            const performQuerySpy = jest
                .spyOn(queryRunner, 'performQuery')
                .mockResolvedValue({ results: [], columns: [], types: [] } as never)

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1' })

            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            await new Promise((resolve) => setTimeout(resolve, 0))

            performQuerySpy.mockClear()

            logic.actions.setSourceQuery({
                ...logic.values.sourceQuery,
                source: {
                    ...logic.values.sourceQuery.source,
                    sendRawQuery: true,
                },
            })

            logic.actions.runQuery()
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(performQuerySpy).toHaveBeenCalled()
            expect(performQuerySpy.mock.calls[0][0]).toMatchObject({
                kind: NodeKind.HogQLQuery,
                query: 'SELECT 1',
                sendRawQuery: undefined,
            })
            expect(performQuerySpy.mock.calls[0][0]).not.toHaveProperty('connectionId')
            expect(logic.values.sendRawQueryEnabled).toEqual(false)
            expect(logic.values.sourceQuery.source.sendRawQuery).toBeUndefined()

            performQuerySpy.mockRestore()
        })
    })

    describe('AI suggestion undo', () => {
        it('delivers an AI fix only to the requesting editor tab', async () => {
            let finish: ((response: [number, { query: string; trace_id: string }]) => void) | undefined
            let started!: () => void
            const requestStarted = new Promise<void>((resolve) => {
                started = resolve
            })
            useMocks({
                post: {
                    '/api/projects/:team_id/fix_hogql/': () =>
                        new Promise<[number, { query: string; trace_id: string }]>((resolve) => {
                            finish = resolve
                            started()
                        }),
                },
            })
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()
            logic.actions.updateTab({ uri: { path: `tab-${TAB_ID}` }, name: 'First query' } as any)
            logic.actions.setQueryInput('SELECT broken')
            const other = sqlEditorLogic({ tabId: 'other-tab', monaco: createMockMonaco(), editor: createMockEditor() })
            other.mount()
            other.actions.updateTab({ uri: { path: 'tab-other-tab' }, name: 'Other query' } as any)
            other.actions.setQueryInput('SELECT 2')
            logic.actions.fixErrors('SELECT broken', 'Unknown identifier')
            await requestStarted
            await expectLogic(logic).toMatchValues({ fixErrorsLoading: true })
            expect(other.values.fixErrorsLoading).toBe(false)
            finish!([200, { query: 'SELECT 1', trace_id: 'example-trace' }])
            await expectLogic(logic).toDispatchActions(['fixErrorsSuccess']).toFinishAllListeners()
            expect(logic.values.suggestionPayload?.suggestedValue).toBe('SELECT 1')
            expect(logic.values.queryInput).toBe('SELECT broken')
            expect(other.values.suggestionPayload).toBeNull()
            expect(other.values.queryInput).toBe('SELECT 2')
            other.unmount()
        })

        const ORIGINAL = 'SELECT 1'
        const ACCEPTED = 'SELECT 2 FROM events'

        function mountWithModel(model: any): any {
            const monaco = createMonacoWithModel(model)
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco, editor: createMockEditor() })
            logic.mount()
            // Establish an active tab so accept/reject can resolve the model URI.
            logic.actions.updateTab({ uri: monaco.Uri.parse(`tab-${TAB_ID}`), name: 'SQL' } as any)
            return monaco
        }

        it('applies an accepted suggestion to the persistent model as an undoable edit', () => {
            const model = createUndoTrackingModel(ORIGINAL)
            mountWithModel(model)

            logic.actions.setQueryInput(ORIGINAL)
            logic.actions._setSuggestionPayload({
                suggestedValue: ACCEPTED,
                originalValue: ORIGINAL,
                source: 'max_ai',
                onAccept: (_shouldRun, actions) => actions.setQueryInput(ACCEPTED),
                onReject: () => {},
            })
            logic.actions.onAcceptSuggestedQueryInput()

            // Undoable edit, not setValue — preserves the existing undo history.
            expect(model.pushEditOperations).toHaveBeenCalledWith(
                [],
                [expect.objectContaining({ text: ACCEPTED })],
                expect.any(Function)
            )
            expect(model.setValue).not.toHaveBeenCalled()
            expect(model.getValue()).toEqual(ACCEPTED)
        })

        // Both cases leave the model already holding the target query, so no undoable edit
        // should be pushed (the no-op guard in applyUndoableModelEdit).
        it.each([
            {
                name: 'the accepted query already matches the model',
                payload: {
                    suggestedValue: ORIGINAL,
                    onAccept: (_shouldRun: boolean, actions: any) => actions.setQueryInput(ORIGINAL),
                    onReject: () => {},
                },
                act: () => logic.actions.onAcceptSuggestedQueryInput(),
            },
            {
                name: 'a suggestion is rejected',
                payload: {
                    suggestedValue: ACCEPTED,
                    onAccept: () => {},
                    onReject: (actions: any) => actions.setQueryInput(ORIGINAL),
                },
                act: () => logic.actions.onRejectSuggestedQueryInput(),
            },
        ])('does not push an undoable edit when $name', ({ payload, act }) => {
            const model = createUndoTrackingModel(ORIGINAL)
            mountWithModel(model)

            logic.actions.setQueryInput(ORIGINAL)
            logic.actions._setSuggestionPayload({ originalValue: ORIGINAL, source: 'max_ai', ...payload })
            act()

            expect(model.pushEditOperations).not.toHaveBeenCalled()
        })
    })

    describe('deleting the open view', () => {
        it('clears the tab and the editor content when the active view is deleted', async () => {
            const viewsLogic = dataWarehouseViewsLogic()
            viewsLogic.mount()

            const model = createUndoTrackingModel(MOCK_VIEW.query.query)
            const monaco = createMonacoWithModel(model)
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco, editor: createMockEditor() })
            logic.mount()
            logic.actions.updateTab({ uri: monaco.Uri.parse(`tab-${TAB_ID}`), name: MOCK_VIEW.name, view: MOCK_VIEW })
            logic.actions.setQueryInput(MOCK_VIEW.query.query)

            viewsLogic.actions.deleteDataWarehouseSavedQuery(MOCK_VIEW.id)
            await expectLogic(viewsLogic).toDispatchActions(['deleteDataWarehouseSavedQuerySuccess'])
            await expectLogic(logic).toFinishAllListeners()

            expect(model.getValue()).toEqual('')
            expect(logic.values.queryInput).toEqual('')
            expect(logic.values.activeTab?.view).toBeUndefined()

            viewsLogic.unmount()
        })

        it('leaves an unrelated tab untouched', async () => {
            const viewsLogic = dataWarehouseViewsLogic()
            viewsLogic.mount()

            const model = createUndoTrackingModel('SELECT 2')
            const monaco = createMonacoWithModel(model)
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco, editor: createMockEditor() })
            logic.mount()
            logic.actions.updateTab({ uri: monaco.Uri.parse(`tab-${TAB_ID}`), name: 'Untitled' })
            logic.actions.setQueryInput('SELECT 2')

            viewsLogic.actions.deleteDataWarehouseSavedQuery(MOCK_VIEW.id)
            await expectLogic(viewsLogic).toDispatchActions(['deleteDataWarehouseSavedQuerySuccess'])
            await expectLogic(viewsLogic).toFinishAllListeners()

            expect(model.getValue()).toEqual('SELECT 2')
            expect(logic.values.queryInput).toEqual('SELECT 2')

            viewsLogic.unmount()
        })
    })

    describe('attaching the dashboard when saving from a dashboard flow', () => {
        const DASHBOARD_ID = 99

        afterEach(() => {
            jest.restoreAllMocks()
        })

        it.each([
            {
                name: 'creates the insight on the dashboard when a dashboardId is set',
                dashboardId: DASHBOARD_ID,
                tileGroup: null,
                expectedGroupWrites: [],
            },
            {
                name: 'creates the insight on no dashboard when no dashboardId is set',
                dashboardId: null,
                tileGroup: null,
                expectedGroupWrites: [],
            },
            {
                name: 'creates the insight in the tile group the add started from',
                dashboardId: DASHBOARD_ID,
                tileGroup: 'target',
                expectedGroupWrites: [[DASHBOARD_ID, { tiles: [{ id: 5, group_key: 'target' }] }]],
            },
        ])('$name', async ({ dashboardId, tileGroup, expectedGroupWrites }) => {
            const createSpy = jest.spyOn(insightsApi, 'create').mockResolvedValue({
                ...MOCK_INSIGHT,
                dashboard_tiles: dashboardId !== null ? [{ id: 5, dashboard_id: dashboardId }] : [],
            })
            const groupWrite = jest.spyOn(dashboardsApi, 'dashboardsPartialUpdate').mockResolvedValue({} as any)

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.createTab('SELECT count() FROM events')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            if (dashboardId !== null) {
                logic.actions.setDashboardId(dashboardId)
                logic.actions.setDashboardTileGroupKey(tileGroup)
            }

            logic.actions.setQueryInput('SELECT 42 AS unrun_edit')
            logic.actions.saveAsInsightSubmit('My SQL insight')
            await expectLogic(logic).toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledTimes(1)
            const createPayload = createSpy.mock.calls[0][0]
            expect(createPayload).toMatchObject({
                name: 'My SQL insight',
                saved: true,
                query: { source: { query: 'SELECT 42 AS unrun_edit' } },
            })
            expect(createPayload).not.toHaveProperty('dashboards')
            expect(createSpy.mock.calls[0][1]).toEqual(dashboardId !== null ? [dashboardId] : [])
            expect(groupWrite.mock.calls.map(([, id, body]) => [id, body])).toEqual(expectedGroupWrites)
        })

        it.each([
            { placement: 'accepted', expectedPath: `/dashboard/${DASHBOARD_ID}` },
            { placement: 'refused', expectedPath: `/insights/${MOCK_INSIGHT_SHORT_ID}` },
        ])(
            'saving an existing insight from a dashboard flow, placement $placement',
            async ({ placement, expectedPath }) => {
                const updateSpy = jest.spyOn(insightsApi, 'update').mockResolvedValue(MOCK_INSIGHT)
                const addToDashboardSpy = jest.spyOn(insightsApi, 'addToDashboard')
                if (placement === 'accepted') {
                    addToDashboardSpy.mockResolvedValue({ id: 2, dashboard_id: DASHBOARD_ID })
                } else {
                    addToDashboardSpy.mockRejectedValue(new ApiError('Non-OK response', 403))
                }

                logic = sqlEditorLogic({
                    tabId: TAB_ID,
                    monaco: createMockMonaco(),
                    editor: createMockEditor(),
                })
                logic.mount()
                editorRootLogic = editorSceneLogic({ tabId: TAB_ID })
                editorRootLogic.mount()

                const insightOnDashboards = {
                    ...MOCK_INSIGHT,
                    dashboard_tiles: [{ id: 1, dashboard_id: 7 }],
                } as InsightModel
                logic.actions.editInsight(MOCK_INSIGHT_QUERY.source.query, insightOnDashboards)
                await expectLogic(logic)
                    .toDispatchActions(['createTab', 'updateTab'])
                    .toMatchValues({ editingInsight: partial({ short_id: MOCK_INSIGHT_SHORT_ID }) })

                logic.actions.setDashboardId(DASHBOARD_ID)
                logic.actions.setQueryInput('SELECT 42 AS unrun_edit')
                logic.actions.updateInsight()
                await expectLogic(logic).toFinishAllListeners()

                expect(updateSpy).toHaveBeenCalledTimes(1)
                const [, updatePayload] = updateSpy.mock.calls[0]
                expect(updatePayload.query).toMatchObject({ source: { query: 'SELECT 42 AS unrun_edit' } })
                expect(updatePayload).not.toHaveProperty('dashboards')
                expect(addToDashboardSpy).toHaveBeenCalledWith(MOCK_INSIGHT.id, DASHBOARD_ID)
                expect(router.values.location.pathname).toContain(expectedPath)
            }
        )
    })

    describe('materialize on save', () => {
        afterEach(() => {
            jest.restoreAllMocks()
        })

        it.each([
            {
                name: 'materializes the created view when materializeAfterSave is true',
                materialize: true,
                materializeResponse: [200, {}],
                toasts: [
                    {
                        type: 'success',
                        message: 'Materialized view successfully created and materialized',
                        button: 'Go to view',
                    },
                ],
            },
            {
                name: 'does not materialize when materializeAfterSave is false',
                materialize: false,
                materializeResponse: [200, {}],
                toasts: [{ type: 'success', message: 'Materialized view successfully created', button: 'Go to view' }],
            },
            {
                name: 'warns that the created view is not materialized when the materialization fails',
                materialize: true,
                materializeResponse: [400, { detail: 'Pick 1 week instead.' }],
                toasts: [
                    {
                        type: 'warning',
                        message: 'Materialized view was created but not materialized. Pick 1 week instead.',
                        button: 'Go to view',
                    },
                ],
            },
        ])('$name', async ({ materialize, materializeResponse, toasts }) => {
            const shownToasts: { type: string; message: unknown; button: string | undefined }[] = []
            const recordToast =
                (type: string) =>
                (message: unknown, options?: { button?: { label: string } }): string => {
                    shownToasts.push({ type, message, button: options?.button?.label })
                    return 'x'
                }
            jest.spyOn(lemonToast, 'success').mockImplementation(recordToast('success'))
            jest.spyOn(lemonToast, 'warning').mockImplementation(recordToast('warning'))
            jest.spyOn(lemonToast, 'error').mockImplementation(recordToast('error'))
            materializeEndpointMock.mockImplementation(() => materializeResponse)

            const viewsLogic = dataWarehouseViewsLogic()
            viewsLogic.mount()

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.createTab('SELECT 1')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            logic.actions.setQueryInput('SELECT 1')

            // saveAsViewSubmit reads the editor's dataNodeLogic for inferred column types; in the
            // app it's mounted by the visualization, so mount a matching one here.
            const editorDataNodeLogic = dataNodeLogic({
                key: logic.values.dataLogicKey,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 1' },
            })
            editorDataNodeLogic.mount()

            logic.actions.saveAsViewSubmit('Materialized view', materialize)

            await expectLogic(viewsLogic).toDispatchActions(['createDataWarehouseSavedQuerySuccess'])
            await expectLogic(viewsLogic).toFinishAllListeners()

            if (materialize) {
                expect(materializeEndpointMock).toHaveBeenCalledTimes(1)
                // Guard against passing the wrong (or undefined) view id to the materialize call.
                expect(materializeEndpointMock).toHaveBeenCalledWith(
                    expect.objectContaining({ params: expect.objectContaining({ id: 'created-view-id' }) })
                )
            } else {
                expect(materializeEndpointMock).toHaveBeenCalledTimes(0)
            }
            expect(shownToasts).toEqual(toasts)

            editorDataNodeLogic.unmount()
            viewsLogic.unmount()
        })

        // Regression: dropping the incremental spread from the create payload silently saves the
        // view as a full refresh even though the user configured incremental in the save dialog.
        it('sends the incremental config with the created view', async () => {
            const viewsLogic = dataWarehouseViewsLogic()
            viewsLogic.mount()

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.createTab('SELECT 1')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            logic.actions.setQueryInput('SELECT 1')

            const editorDataNodeLogic = dataNodeLogic({
                key: logic.values.dataLogicKey,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 1' },
            })
            editorDataNodeLogic.mount()

            let createBody: Record<string, any> | undefined
            useMocks({
                post: {
                    '/api/environments/:team_id/warehouse_saved_queries/': async ({ request }) => {
                        createBody = (await request.json()) as Record<string, any>
                        return [
                            200,
                            {
                                id: 'created-view-id',
                                columns: [],
                                name: 'Incremental view',
                                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 1' },
                                is_materialized: false,
                                latest_history_id: null,
                                sync_frequency: null,
                                status: null,
                                last_run_at: null,
                                latest_error: null,
                            },
                        ]
                    },
                    '/api/projects/:team_id/warehouse_saved_queries/:id/materialize/': materializeEndpointMock,
                },
            })

            const incremental = {
                enabled: true,
                incremental_key: 'timestamp',
                unique_key: ['id'],
                lookback_seconds: 3600,
            }
            logic.actions.saveAsViewSubmit(
                'Incremental view',
                true,
                undefined,
                undefined,
                false,
                undefined,
                incremental,
                'Daily revenue by region'
            )

            await expectLogic(viewsLogic).toDispatchActions(['createDataWarehouseSavedQuerySuccess'])
            await expectLogic(viewsLogic).toFinishAllListeners()

            expect(createBody?.incremental).toEqual(incremental)
            expect(createBody?.description).toEqual('Daily revenue by region')
            expect(materializeEndpointMock).toHaveBeenCalledTimes(1)

            editorDataNodeLogic.unmount()
            viewsLogic.unmount()
        })

        // Regression: a refused unique key used to close the dialog behind a toast, so the user
        // lost the form and never saw which field to fix.
        it.each([
            { name: 'returns a refused key to the dialog', blockedKeys: ['unique_key'], keepsDialogOpen: true },
            { name: 'returns nothing for a refusal that names no field', blockedKeys: [], keepsDialogOpen: false },
        ])('$name', async ({ blockedKeys, keepsDialogOpen }) => {
            jest.spyOn(lemonToast, 'error').mockImplementation(() => 'x')
            const viewsLogic = dataWarehouseViewsLogic()
            viewsLogic.mount()

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.createTab('SELECT 1')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            logic.actions.setQueryInput('SELECT 1')

            const editorDataNodeLogic = dataNodeLogic({
                key: logic.values.dataLogicKey,
                query: { kind: NodeKind.HogQLQuery, query: 'SELECT 1' },
            })
            editorDataNodeLogic.mount()

            useMocks({
                post: {
                    '/api/environments/:team_id/warehouse_saved_queries/': () => [
                        400,
                        {
                            type: 'validation_error',
                            code: 'invalid_input',
                            detail: 'Unique key column "id" can be null.',
                            attr: 'incremental',
                            extra: { blocked_keys: blockedKeys },
                        },
                    ],
                },
            })

            const save = logic.asyncActions.saveAsViewSubmit(
                'Incremental view',
                true,
                undefined,
                undefined,
                false,
                undefined,
                { enabled: true, incremental_key: 'timestamp', unique_key: ['id'], lookback_seconds: 0 }
            )

            if (keepsDialogOpen) {
                await expect(save).resolves.toMatchObject({ attr: 'incremental' })
            } else {
                await expect(save).resolves.toBeUndefined()
            }

            editorDataNodeLogic.unmount()
            viewsLogic.unmount()
        })
    })

    describe('query history', () => {
        it('tags SQL editor runs with the sql_editor product key', async () => {
            const performQuerySpy = jest
                .spyOn(queryRunner, 'performQuery')
                .mockResolvedValue({ results: [], columns: [], types: [] } as never)

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            router.actions.push(urls.sqlEditor(), undefined, { q: 'SELECT 1' })
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])
            await new Promise((resolve) => setTimeout(resolve, 0))

            performQuerySpy.mockClear()
            logic.actions.runQuery()
            await new Promise((resolve) => setTimeout(resolve, 0))

            expect(performQuerySpy).toHaveBeenCalled()
            expect(performQuerySpy.mock.calls[0][0]).toMatchObject({
                kind: NodeKind.HogQLQuery,
                query: 'SELECT 1',
                tags: { productKey: 'sql_editor' },
            })

            performQuerySpy.mockRestore()
        })

        it.each([
            ['query_history' as const, 'Restore', 'Cancel'],
            ['max_ai' as const, 'Accept', 'Reject'],
        ])('suggestions from %s use the %s/%s handlers', async (source, acceptText, rejectText) => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            logic.actions.createTab('SELECT 1')
            await expectLogic(logic).toDispatchActions(['createTab', 'updateTab'])

            logic.actions.setSuggestedQueryInput('SELECT 2', source)
            await expectLogic(logic).toDispatchActions(['setSuggestedQueryInput'])

            expect(logic.values.suggestionPayload).toMatchObject({
                suggestedValue: 'SELECT 2',
                acceptText,
                rejectText,
                source,
            })
        })
    })

    describe('stuck database load recovery', () => {
        it('forces a fresh load on mount when the shared schema loader is stuck loading', async () => {
            // databaseTableListLogic is a shared singleton, so a prior visit can leave
            // `databaseLoading` stuck true (a load that never settled). Reproduce that by making the
            // schema query hang, then mount the editor: it must force a fresh load rather than skip
            // it, otherwise the sources sidebar sits on "Loading..." forever.
            // Non-forced so the only `{ force: true }` load in the action history is the editor's —
            // the schema query hangs, so `databaseLoading` stays true regardless.
            useMocks({ post: { '/api/environments/:team_id/query/': () => new Promise(() => {}) } })
            databaseLogic.actions.loadDatabase()
            await expectLogic(databaseLogic).toMatchValues({ databaseLoading: true })

            logic = sqlEditorLogic({
                tabId: TAB_ID,
                mode: SQLEditorMode.Embedded,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
            })
            logic.mount()

            await expectLogic(logic).toDispatchActions([
                logic.actionCreators.loadDatabase({ force: true, shallow: true }),
            ])
        })
    })

    describe('upstream lineage', () => {
        it('tags the graph with the view it was loaded for and drops it while the next load runs', async () => {
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()

            await expectLogic(logic, () => logic.actions.loadUpstream('view-a')).toDispatchActions([
                'loadUpstreamSuccess',
            ])
            expect(logic.values.upstream?.modelId).toBe('view-a')

            logic.actions.loadUpstream('view-b')
            expect(logic.values.upstream).toBeNull()
            await expectLogic(logic).toDispatchActions(['loadUpstreamSuccess'])
            expect(logic.values.upstream?.modelId).toBe('view-b')
            expect(logic.values.upstreamLoadFailed).toBe(false)
        })

        it('clears the graph and flags the failure when the lineage request fails', async () => {
            useMocks({ get: { '/api/environments/:team_id/data_modeling_nodes/lineage/': () => [500, {}] } })
            logic = sqlEditorLogic({ tabId: TAB_ID, monaco: createMockMonaco(), editor: createMockEditor() })
            logic.mount()

            await expectLogic(logic, () => logic.actions.loadUpstream('view-a')).toDispatchActions([
                'loadUpstreamFailure',
            ])
            expect(logic.values.upstream).toBeNull()
            expect(logic.values.upstreamLoadFailed).toBe(true)
        })
    })

    // Hosts that embed the editor (batch exports) pass preview values, query modifiers and the single-statement
    // option. They must reach the query that runs, and must stay out of `sourceQuery`, which hosts read back and save.
    describe('embedded host options', () => {
        let performQuerySpy: jest.SpyInstance

        const mountEmbedded = (singleStatement?: boolean): void => {
            logic = sqlEditorLogic({
                tabId: TAB_ID,
                mode: SQLEditorMode.Embedded,
                monaco: createMockMonaco(),
                editor: createMockEditor(),
                singleStatement,
            })
            logic.mount()
        }

        const executedHogQLQueries = (): HogQLQuery[] =>
            performQuerySpy.mock.calls
                .map(([query]) => query)
                .filter((query): query is HogQLQuery => query?.kind === NodeKind.HogQLQuery)

        const runAndSettle = async (): Promise<void> => {
            logic.actions.runQuery()
            await expectLogic(logic).toFinishAllListeners()
            await new Promise((resolve) => setTimeout(resolve, 0))
        }

        beforeEach(() => {
            performQuerySpy = jest
                .spyOn(queryRunner, 'performQuery')
                .mockResolvedValue({ results: [], columns: [], types: [] } as never)
        })

        afterEach(() => {
            performQuerySpy.mockRestore()
        })

        it('runs with the host preview values and modifiers without saving them in the source query', async () => {
            mountEmbedded()
            logic.actions.setQueryInput('SELECT event FROM events WHERE timestamp >= {data_interval_start}')
            logic.actions.setPlaceholders([
                { name: 'data_interval_start', description: 'Start', previewValue: '2024-01-14 23:00:00' },
            ])
            logic.actions.setQueryModifiers({ convertToProjectTimezone: false })

            await runAndSettle()

            expect(executedHogQLQueries().at(-1)).toMatchObject({
                values: { data_interval_start: '2024-01-14 23:00:00' },
                modifiers: { convertToProjectTimezone: false },
            })
            expect(logic.values.sourceQuery.source).not.toHaveProperty('values')
            expect(logic.values.sourceQuery.source).not.toHaveProperty('modifiers')
        })

        it.each([
            ['runs a single statement', true, 'SELECT 1', ['SELECT 1']],
            ['does not run more than one statement', true, 'SELECT 1; SELECT 2', []],
            [
                'still runs several statements without the option',
                undefined,
                'SELECT 1; SELECT 2',
                ['SELECT 1; SELECT 2'],
            ],
        ])('singleStatement %s', async (_, singleStatement, queryInput, expectedQueries) => {
            mountEmbedded(singleStatement)
            logic.actions.setQueryInput(queryInput)

            await runAndSettle()

            // The data layer can call performQuery more than once per run, so compare the distinct queries
            expect([...new Set(executedHogQLQueries().map((query) => query.query))]).toEqual(expectedQueries)
        })
    })
})
