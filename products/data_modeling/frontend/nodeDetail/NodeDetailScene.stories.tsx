import type { Decorator, Meta, StoryObj } from '@storybook/react'
import { useEffect, useRef } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { NodeDetailScene } from './NodeDetailScene'

const grantWarehouseAccess: Decorator = function GrantWarehouseAccess(Story): JSX.Element {
    const appContext = window.POSTHOG_APP_CONTEXT
    const original = useRef(appContext ? { appContext, access: appContext.resource_access_control } : null)
    if (appContext) {
        appContext.resource_access_control = {
            ...appContext.resource_access_control,
            [AccessControlResourceType.WarehouseObjects]: AccessControlLevel.Editor,
        }
    }
    useEffect(
        () => () => {
            if (original.current) {
                original.current.appContext.resource_access_control = original.current.access
            }
        },
        [appContext]
    )
    return <Story />
}

const node = {
    id: 'example-node',
    name: 'monthly_revenue_summary_by_region_and_channel',
    type: 'view',
    saved_query_id: 'example-view',
    created_at: '2026-01-10T10:00:00Z',
    updated_at: '2026-01-10T10:00:00Z',
    upstream_count: 2,
    downstream_count: 3,
}
const savedQuery = {
    id: node.saved_query_id,
    name: node.name,
    is_materialized: false,
    created_at: node.created_at,
    created_by: { id: 1, uuid: 'example-user', first_name: 'Casey', last_name: 'Morgan', email: 'casey@example.com' },
    user_access_level: 'editor',
    query: {
        kind: 'HogQLQuery',
        query: 'SELECT region, channel, sum(amount) AS revenue\nFROM orders\nGROUP BY region, channel',
    },
    columns: [
        { name: 'region', type: 'string' },
        { name: 'channel', type: 'string' },
        { name: 'revenue', type: 'float' },
    ],
}

const tableNode = {
    id: 'orders-table-node',
    name: 'postgres.public.orders',
    type: 'table',
    saved_query_id: null,
    origin: 'warehouse',
    warehouse_table_id: '2efce7bc-9b76-442a-8234-33f6fc3e8c7d',
    created_at: '2026-02-11T10:00:00Z',
    updated_at: '2026-09-13T10:00:00Z',
    upstream_count: 0,
    downstream_count: 3,
}

const downstreamNodes = [
    {
        ...node,
        id: 'daily-revenue-node',
        name: 'daily_revenue',
        saved_query_id: 'daily-revenue-view',
        upstream_count: 1,
        downstream_count: 1,
    },
    {
        ...node,
        id: 'customer-health-node',
        name: 'customer_health',
        saved_query_id: 'customer-health-view',
        upstream_count: 1,
        downstream_count: 0,
    },
    {
        ...node,
        id: 'sales-forecast-node',
        name: 'sales_forecast',
        saved_query_id: 'sales-forecast-view',
        upstream_count: 1,
        downstream_count: 0,
    },
]

const tableLineage = (
    sourceNode: Omit<typeof tableNode, 'warehouse_table_id'> & { warehouse_table_id: string | null }
): { nodes: object[]; edges: object[] } => ({
    nodes: [sourceNode, ...downstreamNodes],
    edges: downstreamNodes.map((targetNode, index) => ({
        id: `table-edge-${index + 1}`,
        source_id: sourceNode.id,
        target_id: targetNode.id,
        properties: {},
        created_at: sourceNode.created_at,
        updated_at: sourceNode.updated_at,
    })),
})

const postHogTableNode = {
    ...tableNode,
    id: 'events-table-node',
    name: 'events',
    origin: 'posthog',
    warehouse_table_id: null,
}

const warehouseTable = {
    id: tableNode.warehouse_table_id,
    name: 'postgres_public_orders',
    hogql_name: tableNode.name,
    format: 'Parquet',
    created_by: null,
    created_at: '2026-02-11T10:00:00Z',
    credential: null,
    columns: [
        { name: 'id', type: 'integer' },
        { name: 'customer_id', type: 'integer' },
        { name: 'total', type: 'decimal' },
    ],
    external_data_source: { id: 'source-1' },
    external_schema: { id: 'schema-1' },
}

const warehouseSource = {
    id: 'source-1',
    source_type: 'Postgres',
    access_method: 'warehouse',
    created_by: 'casey@example.com',
    created_at: '2026-02-11T10:00:00Z',
}

const warehouseSchema = {
    id: 'schema-1',
    name: 'public.orders',
    label: 'Orders',
    should_sync: true,
    status: 'Completed',
    latest_error: null,
    last_synced_at: '2026-09-13T09:42:00Z',
    sync_type: 'incremental',
    sync_frequency: '1hour',
}

const emptyDataQualityMocks = {
    '/api/projects/:team_id/data_quality_checks/': () => [200, { count: 0, next: null, previous: null, results: [] }],
    '/api/projects/:team_id/data_quality_checks/health/': () => [200, []],
    '/api/projects/:team_id/data_quality_runs/': () => [200, { count: 0, next: null, previous: null, results: [] }],
}

const meta: Meta<typeof NodeDetailScene> = {
    title: 'Products/Data modeling/Node detail scene',
    component: NodeDetailScene,
    args: { id: node.id },
    decorators: [
        grantWarehouseAccess,
        (Story) => (
            <div className="@container/main-content">
                <Story />
            </div>
        ),
        mswDecorator({}),
    ],
    parameters: {
        layout: 'fullscreen',
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, node],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [200, savedQuery],
                },
            },
        },
        pageUrl: urls.nodeDetail(node.id, 'query'),
        mockDate: '2026-09-14',
        testOptions: { snapshotBrowsers: ['chromium'] },
    },
}
export default meta

type Story = StoryObj<typeof NodeDetailScene>
export const View: Story = {}

export const WarehouseTable: Story = {
    args: { id: tableNode.id },
    parameters: {
        pageUrl: urls.nodeDetail(tableNode.id, 'lineage'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': ({ request }: { request: Request }) =>
                        request.url.includes('/lineage') ? [200, tableLineage(tableNode)] : [200, tableNode],
                    '/api/environments/:team_id/warehouse_tables/:id/': () => [200, warehouseTable],
                    '/api/environments/:team_id/external_data_sources/:id/': () => [200, warehouseSource],
                    '/api/environments/:team_id/external_data_schemas/:id/': () => [200, warehouseSchema],
                    ...emptyDataQualityMocks,
                },
            },
        },
    },
}

export const PostHogTable: Story = {
    args: { id: 'events-table-node' },
    parameters: {
        pageUrl: urls.nodeDetail('events-table-node', 'lineage'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': ({ request }: { request: Request }) =>
                        request.url.includes('/lineage')
                            ? [200, tableLineage(postHogTableNode)]
                            : [200, postHogTableNode],
                    '/api/projects/:team_id/data_quality_checks/subjects/': () => [
                        200,
                        [
                            {
                                subject_type: 'posthog_table',
                                id: 'd4fb61da-50ae-59dc-a94f-f2036dfcfe49',
                                name: 'events',
                                display_name: '',
                                time_column: 'timestamp',
                                columns: { distinct_id: 'String', timestamp: 'DateTime' },
                                editable: true,
                            },
                        ],
                    ],
                    ...emptyDataQualityMocks,
                },
            },
        },
    },
}

export const NarrowView: Story = {
    decorators: [
        (Story) => (
            <div className="@container/main-content w-128 max-w-full">
                <Story />
            </div>
        ),
    ],
}

export const PaginatedColumns: Story = {
    play: async ({ canvas, userEvent }): Promise<void> => {
        await userEvent.click(await canvas.findByRole('button', { name: /^Columns/ }))
    },
    parameters: {
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, node],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        {
                            ...savedQuery,
                            columns: Array.from({ length: 11 }, (_, index) => ({
                                name: `column_${index + 1}`,
                                hogql_value: `column_${index + 1}`,
                                type: 'string',
                                schema_valid: true,
                            })),
                        },
                    ],
                },
            },
        },
    },
}

export const MaterializedView: Story = {
    parameters: {
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, { ...node, type: 'matview' }],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        {
                            ...savedQuery,
                            is_materialized: true,
                            status: 'Completed',
                            sync_frequency: '1hour',
                        },
                    ],
                    '/api/projects/:team_id/data_modeling_jobs/': () => [200, { results: [], count: 0, next: null }],
                },
            },
        },
    },
}

export const RefreshSlowedByPlan: Story = {
    parameters: {
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, { ...node, type: 'matview' }],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        {
                            ...savedQuery,
                            is_materialized: true,
                            status: 'Completed',
                            sync_frequency: '1hour',
                            plan_clamp: {
                                previous_target_seconds: 900,
                                plan_floor_seconds: 3600,
                                at: '2026-09-13T12:00:00Z',
                            },
                        },
                    ],
                    '/api/projects/:team_id/data_modeling_jobs/': () => [200, { results: [], count: 0, next: null }],
                },
            },
        },
        testOptions: { snapshotBrowsers: [] },
    },
}

export const NarrowMaterializedView: Story = {
    ...MaterializedView,
    decorators: NarrowView.decorators,
}

const suspension = {
    clickhouse: { at: '2026-09-13T12:00:00Z', reason: 'The source table orders is unavailable.', job_id: 'run-0' },
}

export const SuspendedWithRunHistory: Story = {
    parameters: {
        pageUrl: urls.nodeDetail(node.id, 'materialization'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [
                        200,
                        { ...node, type: 'matview', suspended: suspension, last_run_status: 'Failed' },
                    ],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        {
                            ...savedQuery,
                            is_materialized: true,
                            status: 'Failed',
                            sync_frequency: '1hour',
                            suspended: suspension,
                        },
                    ],
                    '/api/projects/:team_id/data_modeling_jobs/': ({ request }: { request: Request }) => {
                        const params = new URL(request.url).searchParams
                        // Every run this model has failed, so the last-successful-sync lookup finds nothing.
                        if (params.get('status') === 'Completed') {
                            return [200, { count: 0, next: null, results: [] }]
                        }
                        const offset = Number(params.get('offset') ?? 0)
                        return [
                            200,
                            {
                                count: 25,
                                next: offset < 20 ? '/next' : null,
                                results: Array.from({ length: Math.min(10, 25 - offset) }, (_, index) => ({
                                    id: `run-${offset + index}`,
                                    status: 'Failed',
                                    trigger: index === 0 ? 'manual' : 'scheduled',
                                    rows_materialized: 0,
                                    rows_expected: null,
                                    error: 'The source table orders is unavailable.',
                                    created_at: '2026-09-13T12:00:00Z',
                                    last_run_at: '2026-09-13T12:00:00Z',
                                    updated_at: '2026-09-13T12:00:03Z',
                                })),
                            },
                        ]
                    },
                },
            },
        },
    },
}

export const NarrowSuspendedWithRunHistory: Story = {
    ...SuspendedWithRunHistory,
    decorators: NarrowView.decorators,
}

export const DeletedModel: Story = {
    parameters: {
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, node],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [404, { detail: 'Not found.' }],
                },
            },
        },
    },
}

const QUILL_PARAMETERS = {
    featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV, FEATURE_FLAGS.DATA_CATALOG_RESTRUCTURE],
    testOptions: { snapshotBrowsers: [] },
}

export const QuillView: Story = {
    parameters: QUILL_PARAMETERS,
}

export const QuillAiWrittenDescription: Story = {
    parameters: {
        ...QUILL_PARAMETERS,
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [
                        200,
                        {
                            ...node,
                            description: 'Monthly revenue per region and channel, summed from paid orders.',
                            description_source: 'ai_generated',
                        },
                    ],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [200, savedQuery],
                },
            },
        },
    },
}

export const QuillMaterializedView: Story = {
    parameters: { ...MaterializedView.parameters, ...QUILL_PARAMETERS },
}

export const QuillSuspendedWithRunHistory: Story = {
    parameters: { ...SuspendedWithRunHistory.parameters, ...QUILL_PARAMETERS },
}

export const QuillNarrowSuspendedWithRunHistory: Story = {
    ...QuillSuspendedWithRunHistory,
    decorators: NarrowView.decorators,
}

export const QuillWarehouseTable: Story = {
    args: WarehouseTable.args,
    parameters: { ...WarehouseTable.parameters, ...QUILL_PARAMETERS },
}

export const QuillPostHogTableDataQuality: Story = {
    args: PostHogTable.args,
    parameters: {
        ...PostHogTable.parameters,
        ...QUILL_PARAMETERS,
        pageUrl: urls.nodeDetail('events-table-node', 'data-quality'),
    },
}

export const QuillDeletedModel: Story = {
    parameters: { ...DeletedModel.parameters, ...QUILL_PARAMETERS },
}

export const QuillMaterializationRefreshMode: Story = {
    parameters: {
        ...QUILL_PARAMETERS,
        pageUrl: urls.nodeDetail(node.id, 'materialization'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, { ...node, type: 'matview' }],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        { ...savedQuery, is_materialized: true, status: 'Completed', sync_frequency: '1hour' },
                    ],
                    '/api/projects/:team_id/data_modeling_jobs/': () => [200, { results: [], count: 0, next: null }],
                },
                post: {
                    '/api/environments/:team_id/warehouse_saved_queries/check_incremental/': () => [
                        200,
                        {
                            eligible: true,
                            key_candidates: ['region'],
                            unique_key_candidates: ['region', 'channel'],
                            blockers: [],
                            warnings: [],
                        },
                    ],
                },
            },
        },
    },
}

export const QuillNarrowMaterializationRefreshMode: Story = {
    ...QuillMaterializationRefreshMode,
    decorators: NarrowView.decorators,
}

const snapshotRun = (id: string, createdAt: string): Record<string, unknown> => ({
    id,
    status: 'Completed',
    trigger: 'scheduled',
    run_mode: 'snapshot',
    full_refresh_reason: null,
    rows_materialized: 1200,
    rows_expected: null,
    error: null,
    created_at: createdAt,
    last_run_at: createdAt,
    updated_at: createdAt,
})

export const MaterializationKeepsHistory: Story = {
    parameters: {
        ...MaterializedView.parameters,
        featureFlags: [FEATURE_FLAGS.DATA_MODELING_SNAPSHOT_MATERIALIZATION],
        pageUrl: urls.nodeDetail(node.id, 'materialization'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, { ...node, type: 'matview' }],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        {
                            ...savedQuery,
                            is_materialized: true,
                            status: 'Completed',
                            sync_frequency: '1hour',
                            snapshot: { strategy: 'check', unique_key: ['region', 'channel'] },
                        },
                    ],
                    '/api/projects/:team_id/data_modeling_jobs/': () => [200, { results: [], count: 0, next: null }],
                },
                post: {
                    '/api/environments/:team_id/warehouse_saved_queries/check_incremental/': () => [
                        200,
                        {
                            eligible: true,
                            key_candidates: ['region'],
                            unique_key_candidates: ['region', 'channel'],
                            blockers: [],
                            warnings: [],
                        },
                    ],
                },
            },
        },
    },
}

export const QuillMaterializationKeepsHistory: Story = {
    parameters: {
        ...QUILL_PARAMETERS,
        featureFlags: [...QUILL_PARAMETERS.featureFlags, FEATURE_FLAGS.DATA_MODELING_SNAPSHOT_MATERIALIZATION],
        pageUrl: urls.nodeDetail(node.id, 'materialization'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, { ...node, type: 'matview' }],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        {
                            ...savedQuery,
                            is_materialized: true,
                            status: 'Completed',
                            sync_frequency: '1hour',
                            snapshot: { strategy: 'check', unique_key: ['region', 'channel'] },
                        },
                    ],
                    '/api/projects/:team_id/data_modeling_jobs/': () => [
                        200,
                        {
                            count: 2,
                            next: null,
                            results: [
                                snapshotRun('run-2', '2026-09-13T12:00:00Z'),
                                snapshotRun('run-1', '2026-09-13T11:00:00Z'),
                            ],
                        },
                    ],
                },
                post: {
                    ...QuillMaterializationRefreshMode.parameters?.msw?.mocks?.post,
                    '/api/environments/:team_id/warehouse_saved_queries/:id/check_materialization_change/': [
                        200,
                        {
                            rebuilds: false,
                            history_reset_required: true,
                            history_reset_reason: 'Changing the unique key rebuilds the table.',
                        },
                    ],
                },
            },
        },
    },
}

export const QuillUnmaterializedRunHistory: Story = {
    parameters: {
        ...QUILL_PARAMETERS,
        pageUrl: urls.nodeDetail(node.id, 'materialization'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, node],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [200, savedQuery],
                    '/api/projects/:team_id/data_modeling_jobs/': () => [200, { results: [], count: 0, next: null }],
                },
            },
        },
    },
}

export const QuillRunHistoryFailed: Story = {
    parameters: {
        ...QUILL_PARAMETERS,
        pageUrl: urls.nodeDetail(node.id, 'materialization'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, { ...node, type: 'matview' }],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        { ...savedQuery, is_materialized: true, status: 'Completed', sync_frequency: '1hour' },
                    ],
                    '/api/projects/:team_id/data_modeling_jobs/': () => [500, { detail: 'Server error' }],
                },
            },
        },
    },
}

export const QuillQueryWithoutColumns: Story = {
    play: async ({ canvas, userEvent }): Promise<void> => {
        await userEvent.click(await canvas.findByRole('button', { name: /^Columns/ }))
    },
    parameters: {
        ...QUILL_PARAMETERS,
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': () => [200, node],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [
                        200,
                        { ...savedQuery, columns: [] },
                    ],
                },
            },
        },
    },
}

export const QuillNoConnectedModels: Story = {
    parameters: {
        ...QUILL_PARAMETERS,
        pageUrl: urls.nodeDetail(node.id, 'lineage'),
        msw: {
            mocks: {
                get: {
                    '/api/environments/:team_id/data_modeling_nodes/:id/': ({ request }: { request: Request }) =>
                        request.url.includes('/lineage') ? [200, { nodes: [node], edges: [] }] : [200, node],
                    '/api/environments/:team_id/warehouse_saved_queries/:id/': () => [200, savedQuery],
                },
            },
        },
    },
}

export const QuillRefreshSlowedByPlan: Story = {
    parameters: { ...RefreshSlowedByPlan.parameters, ...QUILL_PARAMETERS },
}
