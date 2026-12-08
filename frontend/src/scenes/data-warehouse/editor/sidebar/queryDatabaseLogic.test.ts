import { MOCK_DEFAULT_TEAM } from '~/lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { IconDocument } from '@posthog/icons'

import { FEATURE_FLAGS } from 'lib/constants'
import type { TreeDataItem } from 'lib/lemon-ui/LemonTree/LemonTree'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { newInternalTab } from 'lib/utils/newInternalTab'
import {
    MANAGED_TRINO_SCHEMA_SCOPE,
    databaseTableListLogic,
} from 'scenes/data-management/database/databaseTableListLogic'

import { propertyDefinitionsList } from '~/generated/core/api'
import { useMocks } from '~/mocks/jest'
import { performQuery } from '~/queries/query'
import { NodeKind } from '~/queries/schema/schema-general'
import type { DatabaseSchemaField } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import type { DataWarehouseSavedQuery, DataWarehouseViewLink } from '~/types'

import { dataCatalogMetricsList } from 'products/data_catalog/frontend/generated/api'
import type { DataCatalogMetricApi } from 'products/data_catalog/frontend/generated/api.schemas'
import { metricsLogic } from 'products/data_catalog/frontend/metricsLogic'
import { groupDirectConnectionTableNodesBySchema } from 'products/data_warehouse/frontend/shared/connectionTableTree'
import { joinsDataLogic } from 'products/data_warehouse/frontend/shared/logics/joinsDataLogic'
import { getSidebarPropertyDefinitionTarget } from 'products/data_warehouse/frontend/shared/propertyDefinitionTarget'

import { dataWarehouseViewsLogic } from '../../saved_queries/dataWarehouseViewsLogic'
import { draftsLogic } from '../draftsLogic'
import { MaterializedViewIcon } from './MaterializedViewIcon'
import {
    getDefaultExpandedRootIds,
    getInitialExpandedFolders,
    queryDatabaseLogic,
    shouldInitializeDirectConnectionExpandedFolders,
} from './queryDatabaseLogic'

jest.mock('lib/utils/newInternalTab')
jest.mock('~/generated/core/api', () => ({
    propertyDefinitionsList: jest.fn(),
}))
jest.mock('~/queries/query')
jest.mock('products/data_catalog/frontend/generated/api', () => ({
    dataCatalogMetricsList: jest.fn(() => Promise.resolve({ results: [], next: null })),
}))

const mockPropertyDefinitionsList = propertyDefinitionsList as jest.Mock
const mockDataCatalogMetricsList = dataCatalogMetricsList as jest.Mock

const buildMetric = (id: string, name: string, definitionKind: string | null): DataCatalogMetricApi => ({
    id,
    name,
    description: '',
    owner: null,
    definition_kind: definitionKind,
    referenced_table_names: [],
    status: 'approved',
    is_drifted: false,
    match_reason: null,
    approved_at: null,
    approved_by: null,
    last_run_at: null,
    created_by: { id: 1, uuid: 'user-uuid', email: 'owner@example.com', type: 'human', hedgehog_config: null },
    created_at: '2026-01-01T00:00:00Z',
    updated_at: null,
})

const jsonField = (name = 'properties'): DatabaseSchemaField => ({
    name,
    hogql_value: name,
    type: 'json',
    schema_valid: true,
})

describe('queryDatabaseLogic', () => {
    describe('property definition targets', () => {
        test.each([
            ['event properties', 'events', 'properties', jsonField(), { type: 'event' }],
            ['qualified event properties', 'posthog.events', 'properties', jsonField(), { type: 'event' }],
            ['qualified person properties', 'posthog.persons', 'properties', jsonField(), { type: 'person' }],
            ['AI event properties', 'ai_events', 'properties', jsonField(), { type: 'event' }],
            ['person properties', 'persons', 'properties', jsonField(), { type: 'person' }],
            ['person properties joined to events', 'events', 'person.properties', jsonField(), { type: 'person' }],
            [
                'group properties joined to events',
                'events',
                'group_2.properties',
                jsonField(),
                { type: 'group', groupTypeIndex: 2 },
            ],
            [
                'physical person properties',
                'events',
                'person_properties',
                jsonField('person_properties'),
                { type: 'person' },
            ],
            ['ambiguous group properties', 'groups', 'properties', jsonField(), null],
            ['warehouse-shaped JSON', 'events', 'metadata', jsonField('metadata'), null],
            [
                'non-JSON properties',
                'events',
                'properties',
                { ...jsonField(), type: 'string' } as DatabaseSchemaField,
                null,
            ],
        ])('%s map to the stored definition type', (_name, tableName, columnPath, field, expected) => {
            expect(getSidebarPropertyDefinitionTarget(tableName, columnPath, field)).toEqual(expected)
        })
    })

    it('stores and resets rename view state in the logic', () => {
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()

        logic.actions.openRenameView({ id: 'view-1', name: 'orders_by_day' })
        expect(logic.values.renameView).toEqual({
            id: 'view-1',
            originalName: 'orders_by_day',
            name: 'orders_by_day',
            isSaving: false,
        })

        logic.actions.setRenameViewName('orders_by_week')
        logic.actions.setRenameViewNameError('Invalid name')
        logic.actions.setRenameViewSubmitError('Rename failed')
        logic.actions.setRenameViewSaving(true)
        expect(logic.values.renameView).toMatchObject({
            name: 'orders_by_week',
            nameError: 'Invalid name',
            submitError: 'Rename failed',
            isSaving: true,
        })

        logic.actions.closeRenameView()
        expect(logic.values.renameView).toBeNull()

        logic.unmount()
    })

    test.each([
        {
            name: 'a join on events shows under both PostHog names',
            sourceTables: ['events'],
            expected: { 'events.orders': 'events', 'posthog.events.orders': 'events' },
        },
        {
            name: 'a join on posthog.events shows under both PostHog names',
            sourceTables: ['posthog.events'],
            expected: { 'events.orders': 'posthog.events', 'posthog.events.orders': 'posthog.events' },
        },
        {
            name: 'saved views differing only by the posthog prefix keep their own joins',
            sourceTables: ['customers', 'posthog.customers'],
            expected: { 'customers.orders': 'customers', 'posthog.customers.orders': 'posthog.customers' },
        },
    ])('$name', ({ sourceTables, expected }) => {
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()
        databaseTableListLogic.findMounted()?.actions.loadDatabaseSuccess({
            tables: { events: { id: 'events', name: 'events', type: 'posthog', fields: {} } },
            joins: [],
        })
        const joins: DataWarehouseViewLink[] = sourceTables.map((sourceTableName) => ({
            id: `join-on-${sourceTableName}`,
            source_table_name: sourceTableName,
            source_table_key: 'distinct_id',
            joining_table_name: 'orders_by_day',
            joining_table_key: 'distinct_id',
            field_name: 'orders',
        }))
        joinsDataLogic.actions.loadJoinsSuccess(joins)

        const sourceTableByKey = Object.fromEntries(
            Object.entries(logic.values.joinsByFieldName).map(([key, join]) => [key, join.source_table_name])
        )
        expect(sourceTableByKey).toEqual(expected)

        logic.unmount()
    })

    it('rejects a rename that matches a warehouse table', () => {
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()
        databaseTableListLogic.findMounted()?.actions.loadDatabaseSuccess({
            tables: {
                orders: {
                    id: 'table-1',
                    name: 'orders',
                    type: 'data_warehouse',
                    fields: {},
                },
            },
            joins: [],
        } as any)

        logic.actions.openRenameView({ id: 'view-1', name: 'orders_by_day' })
        dataWarehouseViewsLogic
            .findMounted()
            ?.actions.loadDataWarehouseSavedQueryDownstreamReferencesSuccess('view-1', [])
        logic.actions.setRenameViewName('orders')
        logic.actions.submitRenameView()

        expect(logic.values.renameView?.nameError).toBe(
            'A table or view with this name already exists. Choose a different name.'
        )
        logic.unmount()
    })

    it('shows a structured name validation error on the rename field', async () => {
        const nameError = 'This name is already in use.'
        useMocks({
            get: {
                '/api/projects/:team_id/warehouse_saved_queries/': { results: [] },
                '/api/projects/:team_id/data_modeling_nodes/lineage/': { nodes: [], edges: [] },
            },
            post: {
                '/api/projects/:team_id/warehouse_saved_queries/:id/rename_plan/': [
                    400,
                    {
                        type: 'validation_error',
                        code: 'invalid_input',
                        detail: 'Invalid input.',
                        attr: null,
                        errors: [{ code: 'invalid', detail: nameError, attr: 'name' }],
                    },
                ],
            },
        })
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()
        const viewsLogic = dataWarehouseViewsLogic.findMounted()!

        await expectLogic(viewsLogic, () => {
            logic.actions.openRenameView({ id: 'view-1', name: 'orders_by_day' })
        }).toDispatchActions(['loadDataWarehouseSavedQueryDownstreamReferencesSuccess'])

        logic.actions.setRenameViewName('orders_by_week')
        await expectLogic(logic, () => {
            logic.actions.submitRenameView()
        }).toFinishAllListeners()

        expect(logic.values.renameView).toMatchObject({ nameError, submitError: undefined })
        logic.unmount()
    })

    describe('renaming a view through its rename plan', () => {
        const dependent = {
            id: 'view-2',
            name: 'orders_report',
            before: 'select * from orders_by_day',
            after: 'select * from orders_by_week',
        }
        const join = {
            id: 'join-1',
            field_name: 'customer',
            source_table_name_before: 'orders_by_day',
            source_table_name_after: 'orders_by_week',
            joining_table_name_before: 'customers',
            joining_table_name_after: 'customers',
        }

        // A child environment: its id differs from its project's, and saved queries belong to the environment.
        const environment = { ...MOCK_DEFAULT_TEAM, id: MOCK_DEFAULT_TEAM.project_id + 1 }
        let renameTeamIds: string[] = []
        let joinSourceNames: string[] = []

        function useRenamePlanMocks(
            plans: { dependents: (typeof dependent)[]; joins?: (typeof join)[]; plan_token: string }[],
            renameResponses: [number, Record<string, unknown>][]
        ): unknown[] {
            const renameBodies: unknown[] = []
            renameTeamIds = []
            joinSourceNames = ['orders_by_day']
            useMocks({
                get: {
                    '/api/projects/:team_id/warehouse_saved_queries/': { results: [] },
                    '/api/projects/:team_id/warehouse_view_link/': () => [
                        200,
                        { results: joinSourceNames.map((source_table_name) => ({ ...join, source_table_name })) },
                    ],
                    '/api/projects/:team_id/data_modeling_nodes/lineage/': { nodes: [], edges: [] },
                },
                post: {
                    '/api/projects/:team_id/warehouse_saved_queries/:id/rename_plan/': ({ params }) => {
                        renameTeamIds.push(String(params.team_id))
                        const plan = plans.length > 1 ? plans.shift()! : plans[0]
                        return [200, { name: 'orders_by_week', blocked: [], joins: [], ...plan }]
                    },
                    '/api/projects/:team_id/warehouse_saved_queries/:id/rename/': async ({ request, params }) => {
                        renameTeamIds.push(String(params.team_id))
                        renameBodies.push(await request.json())
                        joinSourceNames = ['orders_by_week']
                        return renameResponses.length > 1 ? renameResponses.shift()! : renameResponses[0]
                    },
                },
            })
            return renameBodies
        }

        async function openAndSubmit(): Promise<ReturnType<typeof queryDatabaseLogic>> {
            initKeaTests(true, environment)
            const logic = queryDatabaseLogic()
            logic.mount()
            await expectLogic(dataWarehouseViewsLogic.findMounted()!, () => {
                logic.actions.openRenameView({ id: 'view-1', name: 'orders_by_day' })
            }).toDispatchActions(['loadDataWarehouseSavedQueryDownstreamReferencesSuccess'])
            logic.actions.setRenameViewName('orders_by_week')
            await expectLogic(logic, () => logic.actions.submitRenameView()).toFinishAllListeners()
            return logic
        }

        it('renames right away when no model reads the view', async () => {
            const renameBodies = useRenamePlanMocks(
                [{ dependents: [], plan_token: 'token-1' }],
                [[200, { id: 'view-1', name: 'orders_by_week' }]]
            )
            const logic = await openAndSubmit()

            expect(renameBodies).toEqual([{ name: 'orders_by_week', plan_token: 'token-1' }])
            expect(logic.values.renameView).toBeNull()
            logic.unmount()
        })

        it.each([
            ['a view to update', { dependents: [dependent], joins: [] }],
            ['only a join to update', { dependents: [], joins: [join] }],
        ])('shows the plan first when it has %s, then renames with its token', async (_, changes) => {
            const renameBodies = useRenamePlanMocks(
                [{ ...changes, plan_token: 'token-1' }],
                [[200, { id: 'view-1', name: 'orders_by_week' }]]
            )
            const logic = await openAndSubmit()

            expect(renameBodies).toEqual([])
            expect(logic.values.renameView?.plan).toMatchObject(changes)

            await expectLogic(logic, () => logic.actions.submitRenameView()).toFinishAllListeners()
            expect(renameBodies).toEqual([{ name: 'orders_by_week', plan_token: 'token-1' }])
            expect(logic.values.renameView).toBeNull()
            // The rename moved the saved joins, so the sidebar's copy of them is reloaded too.
            await expectLogic(joinsDataLogic).toFinishAllListeners()
            expect(joinsDataLogic.values.joins.map((item) => item.source_table_name)).toEqual(['orders_by_week'])
            logic.unmount()
        })

        it('drops the plan when the name changes', async () => {
            useRenamePlanMocks([{ dependents: [dependent], plan_token: 'token-1' }], [[200, {}]])
            const logic = await openAndSubmit()

            logic.actions.setRenameViewName('orders_by_month')
            expect(logic.values.renameView?.plan).toBeUndefined()
            logic.unmount()
        })

        it.each([
            ['orders by week', true],
            ['orders_by_week', false],
            ['', false],
        ])('shows the name error while typing %p', async (name, hasError) => {
            useRenamePlanMocks([{ dependents: [dependent], plan_token: 'token-1' }], [[200, {}]])
            const logic = await openAndSubmit()

            logic.actions.setRenameViewName(name)
            expect(!!logic.values.renameView?.nameError).toBe(hasError)
            logic.unmount()
        })

        it('loads the new plan when the old one went stale', async () => {
            const renameBodies = useRenamePlanMocks(
                [
                    { dependents: [dependent], plan_token: 'token-1' },
                    { dependents: [dependent, { ...dependent, id: 'view-3' }], plan_token: 'token-2' },
                ],
                [[409, { detail: 'stale' }]]
            )
            const logic = await openAndSubmit()

            await expectLogic(logic, () => logic.actions.submitRenameView()).toFinishAllListeners()

            expect(renameBodies).toEqual([{ name: 'orders_by_week', plan_token: 'token-1' }])
            expect(renameTeamIds).toEqual([String(environment.id), String(environment.id), String(environment.id)])
            expect(logic.values.renameView).toMatchObject({
                plan: { plan_token: 'token-2' },
                submitError: 'The views that reference this one changed. Review the new changes, then rename again.',
            })
            logic.unmount()
        })
    })

    it('loads pre-expanded properties, paginates, and filters them', async () => {
        initKeaTests()
        mockPropertyDefinitionsList
            .mockReset()
            .mockResolvedValueOnce({
                count: 3,
                results: [
                    { id: 'browser', name: '$browser', property_type: 'String' },
                    {
                        id: 'quoted-property',
                        name: '"foo" OR 1=1 OR properties."foo"',
                        property_type: 'String',
                    },
                ],
            })
            .mockResolvedValueOnce({
                count: 3,
                results: [{ id: 'checkout-step', name: 'checkout.step', property_type: 'Numeric' }],
            })
            .mockResolvedValueOnce({
                count: 1,
                results: [{ id: 'browser', name: '$browser', property_type: 'String' }],
            })
        const logic = queryDatabaseLogic()
        logic.mount()
        logic.actions.setExpandedFolders(['sources', 'property-events-properties'])
        await expectLogic(logic, () =>
            databaseTableListLogic.findMounted()?.actions.loadDatabaseSuccess({
                tables: {
                    events: {
                        id: 'events',
                        name: 'events',
                        type: 'posthog',
                        fields: { properties: jsonField() },
                    },
                },
                joins: [],
            })
        ).toDispatchActions(['loadPropertyDefinitionsSuccess'])

        const propertyNode = (): NonNullable<(typeof logic.values.treeData)[number]> | undefined =>
            logic.values.treeData
                .find((item) => item.record?.type === 'sources')
                ?.children?.find((item) => item.name === 'Popular')
                ?.children?.find((item) => item.name === 'events')
                ?.children?.find((item) => item.record?.type === 'property-field')

        expect(propertyNode()?.record?.propertyDefinitionTarget).toEqual({ type: 'event' })
        expect(mockPropertyDefinitionsList).toHaveBeenLastCalledWith(
            expect.any(String),
            expect.objectContaining({ limit: 25, offset: 0, type: 'event' })
        )
        expect(propertyNode()?.children?.map((item) => item.name)).toEqual([
            '$browser',
            '"foo" OR 1=1 OR properties."foo"',
            'Load more',
        ])
        expect(propertyNode()?.children?.[1].record?.hogqlExpression).toEqual(
            'properties.`"foo" OR 1=1 OR properties."foo"`'
        )

        await expectLogic(logic, () =>
            propertyNode()
                ?.children?.find((item) => item.record?.type === 'property-definitions-load-more')
                ?.onClick?.()
        ).toDispatchActions(['loadPropertyDefinitionsSuccess'])

        expect(mockPropertyDefinitionsList).toHaveBeenLastCalledWith(
            expect.any(String),
            expect.objectContaining({ offset: 2, type: 'event' })
        )
        expect(propertyNode()?.children?.map((item) => item.name)).toEqual([
            '$browser',
            '"foo" OR 1=1 OR properties."foo"',
            'checkout.step',
        ])
        expect(propertyNode()?.children?.[2].record?.hogqlExpression).toEqual('properties."checkout.step"')

        await expectLogic(logic, () =>
            logic.actions.setPropertyDefinitionSearch('events:properties', { type: 'event' }, 'browser')
        ).toDispatchActions(['loadPropertyDefinitionsSuccess'])

        expect(mockPropertyDefinitionsList).toHaveBeenLastCalledWith(
            expect.any(String),
            expect.objectContaining({ offset: 0, search: 'browser', type: 'event' })
        )
        databaseTableListLogic.findMounted()?.actions.loadDatabaseSuccess({
            tables: {
                events: {
                    id: 'events',
                    name: 'events',
                    type: 'posthog',
                    fields: { properties: jsonField() },
                },
            },
            joins: [],
        })
        expect(propertyNode()?.children?.map((item) => item.name)).toEqual(['$browser'])
        expect(propertyNode()?.record?.propertyDefinitionSearch).toEqual('browser')

        const browserDefinition = logic.values.propertyDefinitionLists['events:properties'].definitions[0]
        expect(propertyNode()?.children?.[0].record?.propertyDefinition).toEqual(browserDefinition)

        logic.actions.openPropertyDefinitionEditor(browserDefinition)
        expect(logic.values.editingPropertyDefinition).toEqual(browserDefinition)

        logic.actions.updatePropertyDefinition({ ...browserDefinition, property_type: 'Boolean' })
        expect(propertyNode()?.children?.[0].record?.field.type).toEqual('boolean')
        expect(propertyNode()?.children?.[0].record?.propertyDefinition.property_type).toEqual('Boolean')
        expect(logic.values.editingPropertyDefinition).toBeNull()

        logic.actions.updatePropertyDefinition({ ...browserDefinition, hidden: true })
        expect(propertyNode()?.children?.map((item) => item.name)).toEqual(['No matching properties'])

        logic.unmount()
    })

    it('keeps newer property results when overlapping requests resolve out of order', async () => {
        initKeaTests()
        let releaseStaleResponse = (): void => {}
        const staleResponseReleased = new Promise<void>((resolve) => {
            releaseStaleResponse = resolve
        })
        mockPropertyDefinitionsList
            .mockReset()
            .mockImplementationOnce(async () => {
                await staleResponseReleased
                return {
                    count: 1,
                    results: [{ id: 'stale', name: 'stale', property_type: 'String' }],
                }
            })
            .mockResolvedValueOnce({
                count: 1,
                results: [{ id: 'fresh', name: 'fresh', property_type: 'String' }],
            })
        const logic = queryDatabaseLogic()
        logic.mount()

        logic.actions.loadPropertyDefinitions('events:properties', { type: 'event' }, 0)
        await expectLogic(logic, () =>
            logic.actions.loadPropertyDefinitions('events:properties', { type: 'event' }, 0)
        ).toDispatchActions(['loadPropertyDefinitionsSuccess'])
        expect(logic.values.propertyDefinitionLists['events:properties'].definitions.map(({ name }) => name)).toEqual([
            'fresh',
        ])

        releaseStaleResponse()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.propertyDefinitionLists['events:properties'].definitions.map(({ name }) => name)).toEqual([
            'fresh',
        ])
        logic.unmount()
    })

    it('groups direct connection tables into schema folders', () => {
        const grouped = groupDirectConnectionTableNodesBySchema(
            [
                {
                    id: 'table-system.query_log',
                    name: 'system.query_log',
                    type: 'node',
                    record: {
                        type: 'table',
                        table: { name: 'system.query_log' },
                    },
                },
                {
                    id: 'table-system.checkpoints',
                    name: 'system.checkpoints',
                    type: 'node',
                    record: {
                        type: 'table',
                        table: { name: 'system.checkpoints' },
                    },
                },
                {
                    id: 'table-public.accounts',
                    name: 'public.accounts',
                    type: 'node',
                    record: {
                        type: 'table',
                        table: { name: 'public.accounts' },
                    },
                },
            ] as any,
            false
        )

        expect(grouped.map((item) => item.name)).toEqual(['public', 'system'])
        expect(grouped.every((item) => item.icon)).toEqual(true)
        expect(grouped[0].children?.map((item) => item.name)).toEqual(['public.accounts'])
        expect(grouped[1].children?.map((item) => item.name)).toEqual(['system.checkpoints', 'system.query_log'])
        expect(grouped[0].children?.map((item) => item.displayName)).toEqual(['accounts'])
        expect(grouped[1].children?.map((item) => item.displayName)).toEqual(['checkpoints', 'query_log'])
    })

    it('uses the selected source schema when table names are unqualified', () => {
        const grouped = groupDirectConnectionTableNodesBySchema(
            [
                {
                    id: 'table-accounts',
                    name: 'accounts',
                    type: 'node',
                    record: {
                        type: 'table',
                        table: { name: 'accounts' },
                    },
                },
                {
                    id: 'table-events',
                    name: 'events',
                    type: 'node',
                    record: {
                        type: 'table',
                        table: { name: 'events' },
                    },
                },
            ] as any,
            false,
            'analytics'
        )

        expect(grouped.map((item) => item.name)).toEqual(['analytics'])
        expect(grouped[0].icon).toBeTruthy()
        expect(grouped[0].children?.map((item) => item.name)).toEqual(['accounts', 'events'])
        expect(grouped[0].children?.map((item) => item.displayName)).toEqual(['accounts', 'events'])
    })

    it('does not force schema folders open in direct connection mode', () => {
        expect(
            getDefaultExpandedRootIds('source-id', [
                {
                    id: 'schema-system',
                    name: 'system',
                    type: 'node',
                    record: { type: 'source-folder', sourceType: 'system' },
                },
                {
                    id: 'views',
                    name: 'Views',
                    type: 'node',
                    record: { type: 'views' },
                },
            ] as any)
        ).toEqual(['views'])
    })

    it('keeps loading schema folders expanded in direct connection mode', () => {
        expect(
            getDefaultExpandedRootIds('source-id', [
                {
                    id: 'schema-ungrouped',
                    name: 'Tables',
                    type: 'node',
                    record: { type: 'source-folder', sourceType: 'Tables' },
                    children: [
                        {
                            id: 'sources-loading/',
                            name: 'Loading...',
                            type: 'loading-indicator',
                        },
                    ],
                },
                {
                    id: 'views',
                    name: 'Views',
                    type: 'node',
                    record: { type: 'views' },
                },
            ] as any)
        ).toEqual(['schema-ungrouped', 'views'])
    })

    it('expands all schema folders by default for a direct connection', () => {
        expect(
            getInitialExpandedFolders('source-id', [
                {
                    id: 'schema-system',
                    name: 'system',
                    type: 'node',
                    record: { type: 'source-folder', sourceType: 'system' },
                },
                {
                    id: 'schema-public',
                    name: 'public',
                    type: 'node',
                    record: { type: 'source-folder', sourceType: 'public' },
                },
                {
                    id: 'views',
                    name: 'Views',
                    type: 'node',
                    record: { type: 'views' },
                },
            ] as any)
        ).toEqual(expect.arrayContaining(['schema-system', 'schema-public', 'views']))
    })

    it('reinitializes direct connection folders when only legacy defaults are expanded', () => {
        expect(
            shouldInitializeDirectConnectionExpandedFolders(
                [
                    {
                        id: 'schema-system',
                        name: 'system',
                        type: 'node',
                        record: { type: 'source-folder', sourceType: 'system' },
                    },
                    {
                        id: 'schema-public',
                        name: 'public',
                        type: 'node',
                        record: { type: 'source-folder', sourceType: 'public' },
                    },
                    {
                        id: 'views',
                        name: 'Views',
                        type: 'node',
                        record: { type: 'views' },
                    },
                ] as any,
                ['sources', 'views', 'managed-views']
            )
        ).toEqual(true)
    })

    it('does not reinitialize direct connection folders after schema folders are already expanded', () => {
        expect(
            shouldInitializeDirectConnectionExpandedFolders(
                [
                    {
                        id: 'schema-system',
                        name: 'system',
                        type: 'node',
                        record: { type: 'source-folder', sourceType: 'system' },
                    },
                    {
                        id: 'views',
                        name: 'Views',
                        type: 'node',
                        record: { type: 'views' },
                    },
                ] as any,
                ['views', 'schema-system']
            )
        ).toEqual(false)
    })

    it('opens and focuses a located table after the collapsed tree remounts', () => {
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()
        databaseTableListLogic.findMounted()?.actions.loadDatabaseSuccess({
            tables: {
                events: {
                    id: 'events',
                    name: 'events',
                    type: 'posthog',
                    fields: {},
                },
            },
            joins: [],
        })
        const focusItem = jest.fn()

        logic.actions.locateTable('events')

        expect(logic.values.expandedFolders).toEqual(
            expect.arrayContaining(['sources', 'source-Popular', 'table-events'])
        )
        expect(logic.values.tableToLocate).toEqual('events')

        logic.actions.setTreeRef({
            current: {
                focusItem,
                getVisibleItems: () => [],
            },
        })

        expect(focusItem).toHaveBeenCalledWith('table-events', {
            scrollPosition: 'top-third',
            behavior: 'smooth',
        })
        expect(logic.values.tableToLocate).toBeNull()

        logic.unmount()
    })

    describe('failed schema load', () => {
        let logic: ReturnType<typeof queryDatabaseLogic.build>

        const childNames = (sectionType: string): (string | undefined)[] =>
            logic.values.treeData
                .find((item) => item.record?.type === sectionType)
                ?.children?.map((child) => child.name) ?? []

        beforeEach(() => {
            initKeaTests()
            logic = queryDatabaseLogic()
            logic.mount()
        })

        afterEach(() => {
            logic.unmount()
        })

        it('shows the failure and a retry instead of an empty tree', () => {
            databaseTableListLogic.findMounted()?.actions.loadDatabaseFailure('A server error occurred.')

            expect(childNames('sources')).toEqual(["Couldn't load your schema", 'Try again'])
            expect(childNames('managed-views')).toEqual(["Couldn't load your schema", 'Try again'])
        })

        it('retries the schema load when the retry node is clicked', () => {
            databaseTableListLogic.findMounted()?.actions.loadDatabaseFailure('A server error occurred.')

            const retryNode = logic.values.treeData
                .find((item) => item.record?.type === 'sources')
                ?.children?.find((child) => child.record?.type === 'schema-load-retry')

            retryNode?.onClick?.()

            expect(logic.values.databaseLoadError).toEqual(null)
            expect(childNames('sources')).not.toContain("Couldn't load your schema")
        })
    })

    it('groups popular shortcuts and the qualified catalog in browsing and search', () => {
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()
        const names = [
            'sessions',
            'events',
            'groups',
            'persons',
            'logs',
            'posthog.flag_evaluations',
            'posthog.ai_events',
        ]
        databaseTableListLogic.findMounted()?.actions.loadDatabaseSuccess({
            tables: Object.fromEntries(names.map((name) => [name, { id: name, name, type: 'posthog', fields: {} }])),
            joins: [],
        })
        const sources = logic.values.treeData.find((item) => item.id === 'sources')!.children!
        expect(sources.map((item) => item.name)).toEqual(['Popular', 'PostHog'])
        expect(sources[0].children?.map((item) => item.name)).toEqual(['events', 'groups', 'persons', 'sessions'])
        expect(sources[1].children?.map((item) => item.name)).toEqual([
            'posthog.ai_events',
            'posthog.events',
            'posthog.flag_evaluations',
            'posthog.groups',
            'posthog.logs',
            'posthog.persons',
            'posthog.sessions',
        ])
        const tableIds = sources.flatMap((item) => item.children!.map((table) => table.id))
        expect(new Set(tableIds).size).toBe(tableIds.length)
        logic.actions.locateTable('posthog.logs')
        expect(logic.values.expandedFolders).toEqual(
            expect.arrayContaining(['sources', 'source-posthog', 'table-posthog.logs'])
        )
        logic.actions.setSearchTerm('events')
        const searchSources = logic.values.searchTreeData.find((item) => item.record?.type === 'sources')!.children!
        expect(searchSources.map((item) => item.name)).toEqual(['Popular', 'PostHog'])
        expect(searchSources.flatMap((item) => item.children!.map((table) => table.name))).toEqual([
            'events',
            'posthog.ai_events',
            'posthog.events',
        ])
        logic.actions.setSearchTerm('posthog.flag_evaluations')
        expect(logic.values.relevantPosthogTables.map(([table]) => table.name)).toContain('posthog.flag_evaluations')
        logic.unmount()
    })

    it.each([
        ['PostHog', 'posthog'],
        ['System', 'system'],
    ] as const)('limits the default %s category and keeps all search matches', (categoryName, tableType) => {
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()
        const names = Array.from({ length: 20 }, (_, index) => `${tableType}.example_${index + 1}`)
        databaseTableListLogic.findMounted()!.actions.loadDatabaseSuccess({
            tables: {
                events: { id: 'events', name: 'events', type: 'posthog', fields: {} },
                ...Object.fromEntries(names.map((name) => [name, { id: name, name, type: tableType, fields: {} }])),
            },
            joins: [],
        })

        const category = (): TreeDataItem =>
            logic.values.visibleTreeData
                .find((item) => item.record?.type === 'sources')!
                .children!.find((item) => item.name === categoryName)!

        expect(category().children).toHaveLength(16)
        expect(category().children?.at(-1)?.name).toEqual('Show all')
        expect(
            logic.values.visibleTreeData
                .find((item) => item.id === 'sources')!
                .children!.find((item) => item.name === 'Popular')?.children
        ).toHaveLength(1)

        logic.actions.setSearchTerm('example')
        expect(category().children).toHaveLength(20)
        expect(category().children?.every((item) => item.record?.type === 'table')).toEqual(true)

        logic.actions.clearSearch()
        expect(category().children).toHaveLength(16)
        category().children?.at(-1)?.onClick?.()
        expect(category().children).toHaveLength(tableType === 'posthog' ? 21 : 20)

        logic.unmount()
    })

    it('marks only materialized saved views with the materialized view icon', async () => {
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()
        const viewsLogic = dataWarehouseViewsLogic.findMounted()!
        await expectLogic(viewsLogic).toFinishAllListeners()
        viewsLogic.actions.loadDataWarehouseSavedQueriesSuccess(
            [
                ['orders_plain', false],
                ['orders_stored', true],
            ].map(([name, isMaterialized]) => ({
                id: name,
                name,
                status: 'Completed',
                is_materialized: isMaterialized,
                columns: [],
                managed_viewset_kind: null,
            })) as unknown as DataWarehouseSavedQuery[]
        )

        const iconTypeByView = Object.fromEntries(
            logic.values.displayedTreeData
                .find((item) => item.name === 'Views')!
                .children!.map((item) => [item.name, (item.icon as JSX.Element).type])
        )
        expect(iconTypeByView).toEqual({ orders_plain: IconDocument, orders_stored: MaterializedViewIcon })
        logic.unmount()
    })

    it('combines status search tokens with names and clears them when locating a table', async () => {
        initKeaTests()
        const logic = queryDatabaseLogic()
        logic.mount()
        const viewsLogic = dataWarehouseViewsLogic.findMounted()!
        await expectLogic(viewsLogic).toFinishAllListeners()
        viewsLogic.actions.loadDataWarehouseSavedQueriesSuccess(
            [
                ['orders_daily', 'Failed'],
                ['orders_weekly', 'Completed'],
                ['revenue_daily', 'Failed'],
            ].map(([name, status]) => ({
                id: name,
                name,
                status,
                is_materialized: true,
                columns: [],
                managed_viewset_kind: null,
            })) as unknown as DataWarehouseSavedQuery[]
        )

        await expectLogic(logic, () => logic.actions.setSearchTerm('status:f')).toNotHaveDispatchedActions([
            'ensureAllTableFields',
        ])
        logic.actions.clearSearch()

        logic.actions.toggleMaterializationStatusFilter('Failed')
        expect(logic.values.searchTerm).toEqual('status:failed')
        expect(logic.values.searchText).toEqual('')
        expect(logic.values.displayedTreeData.map((item) => item.name)).toEqual(['Views'])
        expect(logic.values.displayedTreeData[0].children!.map((item) => item.name)).toEqual([
            'orders_daily',
            'revenue_daily',
        ])

        logic.actions.setSearchTerm('orders status:failed')
        expect(logic.values.searchText).toEqual('orders')
        expect(logic.values.displayedTreeData[0].children!.map((item) => item.name)).toEqual(['orders_daily'])
        logic.actions.toggleMaterializationStatusFilter('Completed')
        expect(logic.values.searchTerm).toEqual('orders status:failed status:completed')
        expect(logic.values.displayedTreeData[0].children!.map((item) => item.name)).toEqual([
            'orders_daily',
            'orders_weekly',
        ])
        logic.actions.toggleMaterializationStatusFilter('Failed')
        expect(logic.values.displayedTreeData[0].children!.map((item) => item.name)).toEqual(['orders_weekly'])
        logic.actions.toggleMaterializationStatusFilter('Completed')
        expect(logic.values.materializationStatusFilters).toEqual([])
        expect(logic.values.searchTerm).toEqual('orders')
        logic.actions.toggleMaterializationStatusFilter('Failed')
        logic.actions.setSearchTerm('orders_weekly status:failed')
        expect(logic.values.displayedTreeData).toEqual([])
        logic.actions.clearSearch()
        expect(logic.values.materializationStatusFilters).toEqual([])
        expect(logic.values.displayedTreeData.find((item) => item.name === 'Views')!.children).toHaveLength(3)

        logic.actions.toggleMaterializationStatusFilter('Failed')
        logic.actions.locateTable('events')
        expect(logic.values.materializationStatusFilters).toEqual([])
        logic.unmount()
    })

    it('lists only SQL metrics under a metrics section in browsing and search', async () => {
        initKeaTests()
        mockDataCatalogMetricsList.mockResolvedValueOnce({
            results: [
                buildMetric('m-2', 'weekly_revenue', 'HogQLQuery'),
                buildMetric('m-1', 'active_users', 'HogQLQuery'),
                buildMetric('m-3', 'revenue_trend', 'TrendsQuery'),
                buildMetric('m-4', 'revenue_stub', null),
            ],
            next: null,
        })
        const logic = queryDatabaseLogic()
        logic.mount()

        const loadingMetrics = logic.values.treeData.find((item) => item.id === 'metrics')!
        expect(loadingMetrics.children!.map((item) => item.type)).toEqual(Array(3).fill('loading-indicator'))
        await expectLogic(metricsLogic.findMounted()!).toDispatchActions(['loadMetricsSuccess'])

        const metrics = logic.values.treeData.find((item) => item.id === 'metrics')!
        expect(metrics.children!.map((item) => [item.id, item.record?.type])).toEqual([
            ['metric-m-1', 'metric'],
            ['metric-m-2', 'metric'],
        ])

        logic.actions.setSearchTerm('revenue')
        const searchMetrics = logic.values.searchTreeData.find((item) => item.id === 'search-metrics')!
        expect(searchMetrics.children!.map((item) => item.id)).toEqual(['search-metric-m-2'])

        metricsLogic.findMounted()!.actions.loadMetricsSuccess([buildMetric('m-3', 'revenue_trend', 'TrendsQuery')])
        expect(logic.values.searchTreeData.find((item) => item.id === 'search-metrics')).toBeUndefined()
        logic.actions.setSearchTerm('')
        expect(logic.values.treeData.find((item) => item.id === 'metrics')).toBeUndefined()
        logic.unmount()
    })

    it.each([
        ['a server error', { status: 500 }, ["Couldn't load metrics", 'Try again']],
        ['a permission denial', { status: 403, code: 'permission_denied' }, null],
    ])('handles %s when loading metrics', async (_case, error, expectedChildNames) => {
        initKeaTests()
        mockDataCatalogMetricsList.mockRejectedValueOnce(error)
        const logic = queryDatabaseLogic()
        logic.mount()
        logic.values.treeData
        await expectLogic(metricsLogic.findMounted()!).toDispatchActions(['loadMetricsFailure'])

        const metrics = logic.values.treeData.find((item) => item.id === 'metrics')
        expect(metrics?.children?.map((item) => item.name) ?? null).toEqual(expectedChildNames)
        logic.unmount()
    })

    it('loads metrics again from the retry node', async () => {
        initKeaTests()
        mockDataCatalogMetricsList
            .mockRejectedValueOnce({ status: 500 })
            .mockResolvedValueOnce({ results: [buildMetric('m-1', 'active_users', 'HogQLQuery')], next: null })
        const logic = queryDatabaseLogic()
        logic.mount()
        logic.values.treeData
        await expectLogic(metricsLogic.findMounted()!).toDispatchActions(['loadMetricsFailure'])

        const retryNode = logic.values.treeData
            .find((item) => item.id === 'metrics')
            ?.children?.find((item) => item.name === 'Try again')
        expect(retryNode?.onClick).toBeTruthy()
        retryNode?.onClick?.()
        await expectLogic(metricsLogic.findMounted()!).toDispatchActions(['loadMetricsSuccess'])

        const metrics = logic.values.treeData.find((item) => item.id === 'metrics')!
        expect(metrics.children!.map((item) => item.id)).toEqual(['metric-m-1'])
        logic.unmount()
    })

    describe('lazy schema hydration', () => {
        let logic: ReturnType<typeof queryDatabaseLogic.build>
        let dbLogic: ReturnType<typeof databaseTableListLogic.build>

        const findTableNode = (name = 'events'): any =>
            logic.values.treeData
                .find((item) => item.record?.type === 'sources')
                ?.children?.flatMap((child) => child.children ?? [])
                .find((child) => child.id === `table-${name}`)

        beforeEach(async () => {
            initKeaTests()
            // Earlier tests persist expanded folders; a restored expansion would trigger hydration
            // before the assertions below stage their own state.
            localStorage.clear()
            ;(performQuery as jest.Mock).mockResolvedValue({ tables: {}, joins: [] })
            logic = queryDatabaseLogic()
            logic.mount()
            dbLogic = databaseTableListLogic.findMounted()! as ReturnType<typeof databaseTableListLogic.build>
            await expectLogic(dbLogic).toFinishAllListeners()
            dbLogic.actions.loadDatabaseSuccess({
                tables: {
                    events: { id: 'events', name: 'events', type: 'posthog', fields: {} },
                    persons: { id: 'persons', name: 'persons', type: 'posthog', fields: {} },
                    'posthog.ai_events': {
                        id: 'posthog.ai_events',
                        name: 'posthog.ai_events',
                        type: 'posthog',
                        fields: {},
                    },
                },
                joins: [],
            })
            dbLogic.actions.setDatabaseFieldsComplete(false)
        })

        afterEach(() => {
            logic.unmount()
            jest.clearAllMocks()
        })

        it.each([
            ['lazy_table', false],
            ['view', false],
            ['materialized_view', false],
            ['view', true],
        ] as const)('hydrates a %s join and its nested join (restored: %s)', async (type, restored) => {
            const viewsLogic = dataWarehouseViewsLogic.findMounted()!
            await expectLogic(viewsLogic).toFinishAllListeners()
            viewsLogic.actions.loadDataWarehouseSavedQueriesSuccess([
                {
                    id: 'saved-view',
                    name: 'saved_events',
                    status: 'Completed',
                    columns: [],
                    managed_viewset_kind: null,
                } as unknown as DataWarehouseSavedQuery,
            ])
            const savedView = {
                id: 'saved-view',
                name: 'saved_events',
                type: 'view' as const,
                fields: {},
                query: { kind: NodeKind.HogQLQuery as const, query: 'SELECT event FROM events' },
            }
            dbLogic.actions.loadDatabaseSuccess({
                tables: { ...dbLogic.values.database!.tables, saved_events: savedView },
                joins: [],
            })
            dbLogic.actions.setDatabaseFieldsComplete(false)
            const placeholder = findTableNode()?.children?.[0]
            expect(placeholder?.type).toEqual('loading-indicator')
            expect(placeholder?.record?.pendingTableName).toEqual('events')

            expect(performQuery).not.toHaveBeenCalled()
            logic.actions.toggleFolderOpen('table-events', false)
            await expectLogic(dbLogic).toFinishAllListeners()

            expect(performQuery).toHaveBeenCalledWith(expect.objectContaining({ tables: ['events'] }))

            dbLogic.actions.hydrateTableFieldsSuccess(['events'], {
                events: {
                    id: 'events',
                    name: 'events',
                    type: 'posthog',
                    fields: {
                        uuid: { name: 'uuid', hogql_value: 'uuid', type: 'string', schema_valid: true },
                        saved: {
                            name: 'saved',
                            hogql_value: 'saved',
                            type,
                            table: '`saved_events`',
                            fields: ['event', 'person'],
                            schema_valid: true,
                        },
                    },
                } as any,
            })

            const columnNames = findTableNode()?.children?.map((child: any) => child.name)
            expect(columnNames).toEqual(['uuid', 'saved'])
            expect(performQuery).toHaveBeenCalledTimes(1)
            const findJoin = (): any => findTableNode()?.children?.find((child: any) => child.name === 'saved')
            const joinNode = findJoin()
            expect(joinNode).toBeTruthy()
            ;(performQuery as jest.Mock).mockResolvedValueOnce({
                tables: {
                    saved_events: {
                        ...savedView,
                        fields: {
                            event: { name: 'event', hogql_value: 'event', type: 'string', schema_valid: true },
                            person: {
                                name: 'person',
                                hogql_value: 'person',
                                type: 'lazy_table',
                                table: 'persons',
                                schema_valid: true,
                            },
                        },
                    },
                },
                joins: [],
            })
            if (restored) {
                logic.actions.setExpandedFolders(['sources', 'source-Popular', 'table-events', joinNode.id], null)
            } else {
                logic.actions.toggleFolderOpen(joinNode.id, false)
            }
            await expectLogic(dbLogic).toFinishAllListeners()
            expect(performQuery).toHaveBeenLastCalledWith(expect.objectContaining({ tables: ['saved_events'] }))
            expect(findJoin()?.children).toEqual([
                expect.objectContaining({
                    name: 'event',
                    record: expect.objectContaining({ field: expect.objectContaining({ type: 'string' }) }),
                }),
                expect.objectContaining({ name: 'person', record: expect.objectContaining({ type: 'lazy-table' }) }),
            ])
            expect(performQuery).toHaveBeenCalledTimes(2)
            const nestedJoin = findJoin().children[1]
            logic.actions.toggleFolderOpen(nestedJoin.id, false)
            await expectLogic(dbLogic).toFinishAllListeners()
            expect(performQuery).toHaveBeenLastCalledWith(expect.objectContaining({ tables: ['persons'] }))
        })

        it.each(['events', 'posthog.events', 'posthog.ai_events'])(
            'hydrates %s and defers joined fields until expansion',
            async (name) => {
                const schemaName = name === 'posthog.ai_events' ? name : 'events'
                const placeholder = findTableNode(name)?.children?.[0]
                expect(placeholder?.type).toEqual('loading-indicator')
                expect(placeholder?.record?.pendingTableName).toEqual(schemaName)

                expect(performQuery).not.toHaveBeenCalled()
                logic.actions.toggleFolderOpen(`table-${name}`, false)
                await expectLogic(dbLogic).toFinishAllListeners()

                expect(performQuery).toHaveBeenCalledWith(expect.objectContaining({ tables: [schemaName] }))

                dbLogic.actions.hydrateTableFieldsSuccess([schemaName], {
                    [schemaName]: {
                        id: schemaName,
                        name: schemaName,
                        type: 'posthog',
                        fields: {
                            uuid: { name: 'uuid', hogql_value: 'uuid', type: 'string', schema_valid: true },
                            person: {
                                name: 'person',
                                hogql_value: 'person',
                                type: 'lazy_table',
                                table: 'persons',
                                schema_valid: true,
                            },
                        },
                    } as any,
                })

                const columnNames = findTableNode(name)?.children?.map((child: any) => child.name)
                expect(columnNames).toEqual(['uuid', 'person'])
                expect(performQuery).toHaveBeenCalledTimes(1)
                if (schemaName === 'events') {
                    logic.actions.toggleFolderOpen(`table-${name === 'events' ? 'posthog.events' : 'events'}`, false)
                }
                logic.actions.selectSchema(findTableNode(name).record.table)
                await expectLogic(dbLogic).toFinishAllListeners()
                expect(performQuery).toHaveBeenCalledTimes(1)
                expect(
                    logic.values.sidebarOverlayTreeItems.map((item) => ('name' in item ? item.name : undefined))
                ).toEqual(['uuid', 'person'])
                const joinNode = findTableNode(name)?.children?.find(
                    (child: any) => child.record?.type === 'lazy-table'
                )
                expect(joinNode).toBeTruthy()
                logic.actions.toggleFolderOpen(joinNode.id, false)
                await expectLogic(dbLogic).toFinishAllListeners()
                expect(performQuery).toHaveBeenLastCalledWith(expect.objectContaining({ tables: ['persons'] }))
            }
        )

        it.each(['view', 'materialized_view'] as const)(
            'hydrates a saved %s on expansion and shares fields with the overlay and joins',
            async (type) => {
                const viewsLogic = dataWarehouseViewsLogic.findMounted()!
                await expectLogic(viewsLogic).toFinishAllListeners()
                const view = {
                    id: 'saved-view',
                    name: 'saved_events',
                    status: 'Completed',
                    columns: [],
                    managed_viewset_kind: null,
                    is_materialized: type === 'materialized_view',
                } as unknown as DataWarehouseSavedQuery
                viewsLogic.actions.loadDataWarehouseSavedQueriesSuccess([view])
                dbLogic.actions.loadDatabaseSuccess({
                    tables: {
                        ...dbLogic.values.database!.tables,
                        saved_events: {
                            id: view.id,
                            name: view.name,
                            type,
                            fields: {},
                            query: { kind: NodeKind.HogQLQuery, query: 'SELECT event FROM events' },
                        },
                    },
                    joins: [],
                })
                dbLogic.actions.setDatabaseFieldsComplete(false)
                const findView = (): any =>
                    logic.values.treeData
                        .find((item) => item.id === 'views')
                        ?.children?.find((item) => item.id === 'view-saved-view')
                expect(findView()?.children?.[0]?.record?.pendingTableName).toBe(view.name)
                expect(performQuery).not.toHaveBeenCalled()
                ;(performQuery as jest.Mock).mockRejectedValueOnce(new Error('Field request failed'))
                logic.actions.toggleFolderOpen('view-saved-view', false)
                await expectLogic(dbLogic).toFinishAllListeners()
                expect(findView()?.children?.[0]?.record?.type).toBe('fields-load-error')

                ;(performQuery as jest.Mock).mockResolvedValueOnce({
                    tables: {
                        saved_events: {
                            id: view.id,
                            name: view.name,
                            type,
                            fields: {
                                event: { name: 'event', hogql_value: 'event', type: 'string', schema_valid: true },
                                person: {
                                    name: 'person',
                                    hogql_value: 'person',
                                    type: 'lazy_table',
                                    table: 'persons',
                                    schema_valid: true,
                                },
                            },
                        },
                    },
                })
                logic.actions.toggleFolderOpen('view-saved-view', true)
                logic.actions.toggleFolderOpen('view-saved-view', false)
                await expectLogic(dbLogic).toFinishAllListeners()
                expect(performQuery).toHaveBeenLastCalledWith(expect.objectContaining({ tables: [view.name] }))
                expect(findView()?.children?.map((child: any) => child.name)).toEqual(['event', 'person'])
                logic.actions.selectSchema(view)
                expect(logic.values.sidebarOverlayTreeItems).toEqual([
                    expect.objectContaining({ name: 'event' }),
                    expect.objectContaining({ name: 'person' }),
                ])
                logic.actions.toggleFolderOpen('view-saved-view', true)
                logic.actions.toggleFolderOpen('view-saved-view', false)
                await expectLogic(dbLogic).toFinishAllListeners()
                expect(performQuery).toHaveBeenCalledTimes(2)

                const joinNode = findView()?.children?.find((child: any) => child.record?.type === 'lazy-table')
                logic.actions.toggleFolderOpen(joinNode.id, false)
                await expectLogic(dbLogic).toFinishAllListeners()
                expect(performQuery).toHaveBeenLastCalledWith(expect.objectContaining({ tables: ['persons'] }))
            }
        )

        it('shows an error node when hydrating a table failed', () => {
            dbLogic.actions.hydrateTableFieldsStart(['events'])
            dbLogic.actions.hydrateTableFieldsFailure(['events'])

            const errorNode = findTableNode()?.children?.[0]
            expect(errorNode?.record?.type).toEqual('fields-load-error')
        })
    })

    describe('direct connection state', () => {
        const seedConnectionSchema = (
            database: Parameters<ReturnType<typeof databaseTableListLogic.build>['actions']['loadDatabaseSuccess']>[0]
        ): void => {
            const databaseLogic = databaseTableListLogic.findMounted()!
            databaseLogic.actions.setDatabaseConnectionId(databaseLogic.values.connectionId)
            databaseLogic.actions.loadDatabaseSuccess(database)
        }

        let logic: ReturnType<typeof queryDatabaseLogic.build>

        beforeEach(async () => {
            initKeaTests()
            ;(performQuery as jest.Mock).mockResolvedValue({ tables: {}, joins: [] })
            logic = queryDatabaseLogic()
            logic.mount()
            const databaseLogic = databaseTableListLogic.findMounted()!
            await expectLogic(databaseLogic).toFinishAllListeners()
            databaseLogic.actions.setConnection('source-id')
            ;(performQuery as jest.Mock).mockClear()
        })

        afterEach(() => {
            logic.unmount()
            jest.clearAllMocks()
        })

        it.each([15, 18])('shows all %s tables through expansion and search', (count) => {
            const databaseLogic = databaseTableListLogic.findMounted()!
            const tables = Object.fromEntries(
                ['public', 'archive'].flatMap((schema) =>
                    Array.from({ length: count }, (_, index) => {
                        const name = `${schema}.example_${String(index + 1).padStart(2, '0')}`
                        return [
                            name,
                            {
                                id: name,
                                name,
                                type: 'data_warehouse',
                                fields: {},
                                source: {
                                    id: 'source-id',
                                    status: 'Running',
                                    source_type: 'Postgres',
                                    prefix: '',
                                    access_method: 'direct',
                                },
                            },
                        ]
                    })
                )
            )
            seedConnectionSchema({ tables, joins: [] } as any)

            const category = (): any => logic.values.visibleTreeData.find((item) => item.name === 'public')
            expect(category().children.filter((item: any) => item.record?.type === 'table')).toHaveLength(15)
            expect(category().children.at(-1).name).toEqual(count > 15 ? 'Show all' : 'public.example_15')
            expect(logic.values.displayedTreeData.find((item) => item.name === 'public')?.children).toHaveLength(count)

            if (count > 15) {
                const focusItem = jest.fn()
                logic.actions.setTreeRef({ current: { focusItem, getVisibleItems: () => [] } })
                category().children.at(-1).onClick()
                expect(category().children).toHaveLength(count)
                expect(category().children.at(-1).name).toEqual('public.example_18')
                expect(logic.values.visibleTreeData.find((item) => item.name === 'archive')?.children).toHaveLength(16)
                expect(focusItem).toHaveBeenCalledWith('table-public.example_16')
            }

            logic.actions.setSearchTerm('example')
            expect(logic.values.visibleTreeData.every((item) => item.children?.length === count)).toEqual(true)
            expect(logic.values.visibleTreeData.flatMap((item) => item.children ?? [])).toHaveLength(count * 2)

            logic.actions.clearSearch()
            expect(category().children).toHaveLength(count)
            databaseLogic.actions.setConnection('another-source')
            seedConnectionSchema({ tables, joins: [] } as any)
            expect(category().children).toHaveLength(count > 15 ? 16 : 15)
        })

        it.each([1, 15, 18])('reveals only the necessary tables when locating table %i', (tableNumber) => {
            seedConnectionSchema({
                tables: Object.fromEntries(
                    Array.from({ length: 18 }, (_, index) => {
                        const name = `public.example_${String(index + 1).padStart(2, '0')}`
                        return [name, { id: name, name, type: 'data_warehouse', fields: {} }]
                    })
                ),
                joins: [],
            } as any)

            const focusItem = jest.fn()
            logic.actions.setTreeRef({ current: { focusItem, getVisibleItems: () => [] } })
            const tableName = `public.example_${String(tableNumber).padStart(2, '0')}`
            logic.actions.locateTable(tableName)

            expect(logic.values.visibleTreeData[0].children).toHaveLength(tableNumber <= 15 ? 16 : 18)
            expect(logic.values.visibleTreeData[0].children?.at(-1)?.name).toEqual(
                tableNumber <= 15 ? 'Show all' : 'public.example_18'
            )
            expect(logic.values.expandedItemIds).toContain(`table-${tableName}`)
            expect(focusItem).toHaveBeenLastCalledWith(`table-${tableName}`, {
                scrollPosition: 'top-third',
                behavior: 'smooth',
            })
            if (tableNumber <= 15) {
                expect(focusItem).toHaveBeenCalledTimes(1)
            }
        })

        it('shows a direct schema failure and retry at the root of the sidebar', () => {
            databaseTableListLogic.findMounted()?.actions.loadDatabaseFailure('Connection failed.')

            expect(logic.values.displayedTreeData.map((item) => item.name)).toEqual([
                "Couldn't load your schema",
                'Try again',
            ])
        })

        it('links an empty direct schema to table configuration', () => {
            seedConnectionSchema({ tables: {}, joins: [] })

            expect(logic.values.displayedTreeData.map((item) => item.name)).toEqual([
                'No queryable tables',
                'Configure tables',
            ])

            logic.values.displayedTreeData
                .find((item) => item.record?.type === 'direct-connection-configure')
                ?.onClick?.()

            expect(newInternalTab).toHaveBeenCalledWith(
                expect.stringContaining('/data-management/sources/managed-source-id/schemas')
            )
        })

        it('treats status syntax as literal search text', () => {
            seedConnectionSchema({
                tables: {
                    'public.accounts': {
                        id: 'accounts',
                        name: 'public.accounts',
                        type: 'data_warehouse',
                        fields: {},
                    },
                },
                joins: [],
            } as any)
            logic.actions.setSearchTerm('status:failed')

            expect(logic.values.searchText).toEqual('status:failed')
            expect(logic.values.materializationStatusFilters).toEqual([])
            expect(logic.values.displayedTreeData).toEqual([])
        })

        it.each(['source-id', MANAGED_TRINO_SCHEMA_SCOPE])('hides unrelated folders for schema scope %s', (scope) => {
            databaseTableListLogic.findMounted()?.actions.setConnection(scope)
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.EDITOR_DRAFTS], {
                [FEATURE_FLAGS.EDITOR_DRAFTS]: true,
            })
            draftsLogic.actions.setDrafts([{ id: 'draft-id', name: 'test_draft' }] as any)
            metricsLogic.findMounted()!.actions.loadMetricsSuccess([buildMetric('m-1', 'daily_revenue', 'HogQLQuery')])
            logic.actions.loadQueryTabStateSuccess({
                id: 'query-tab-state-id',
                state: {
                    editorModelsStateKey: JSON.stringify([{ name: 'Untitled 1', query: 'SELECT 1' }]),
                },
            } as any)
            seedConnectionSchema({
                tables: {
                    'public.accounts': {
                        id: 'accounts',
                        name: 'public.accounts',
                        type: 'data_warehouse',
                        fields: {},
                        source: {
                            id: 'source-id',
                            status: 'Running',
                            source_type: 'Trino',
                            prefix: '',
                            access_method: 'direct',
                        },
                    },
                },
                joins: [],
            } as any)

            expect(logic.values.displayedTreeData.map((item) => item.name)).toEqual(['public'])
        })

        it.each([
            { scope: null, schemaFails: false, expectedViews: ['clickhouse_view'] },
            {
                scope: MANAGED_TRINO_SCHEMA_SCOPE,
                schemaFails: false,
                expectedViews: ['trino_hogql_view', 'trino_view'],
            },
            {
                scope: MANAGED_TRINO_SCHEMA_SCOPE,
                schemaFails: true,
                expectedViews: ['trino_hogql_view', 'trino_view'],
            },
            { scope: 'source-id', schemaFails: false, expectedViews: ['connection_view'] },
            { scope: 'source-id', schemaFails: true, expectedViews: ['connection_view'] },
            { scope: 'another-source', schemaFails: false, expectedViews: [] },
            { scope: null, schemaFails: false, search: 'trino', expectedViews: [] },
            { scope: null, schemaFails: false, onlyTrino: true, expectedViews: [] },
        ])(
            'lists each view only under the engine that runs it (scope $scope, schema fails $schemaFails)',
            async ({ scope, schemaFails, search, onlyTrino, expectedViews }) => {
                const viewsLogic = dataWarehouseViewsLogic.findMounted()!
                await expectLogic(viewsLogic).toFinishAllListeners()
                const capabilities = (referenceable: boolean): Record<string, unknown> => ({
                    materialize: { available: referenceable, reason: referenceable ? null : 'Not here.' },
                    lineage: { available: referenceable, reason: referenceable ? null : 'Not here.' },
                    referenceable_from_clickhouse: {
                        available: referenceable,
                        reason: referenceable ? null : 'Not here.',
                    },
                })
                viewsLogic.actions.loadDataWarehouseSavedQueriesSuccess(
                    [
                        {
                            name: 'trino_view',
                            engine: { target: 'managed_trino', dialect: 'raw', capabilities: capabilities(false) },
                        },
                        {
                            name: 'trino_hogql_view',
                            engine: { target: 'managed_trino', dialect: 'hogql', capabilities: capabilities(true) },
                        },
                        {
                            name: 'clickhouse_view',
                            engine: { target: 'clickhouse', dialect: 'hogql', capabilities: capabilities(true) },
                        },
                        {
                            name: 'connection_view',
                            engine: {
                                target: 'connection',
                                dialect: 'hogql',
                                connection_id: 'source-id',
                                capabilities: capabilities(false),
                            },
                        },
                    ]
                        .filter((view) => !onlyTrino || view.name === 'trino_view')
                        .map((view) => ({
                            ...view,
                            id: view.name,
                            status: 'Completed',
                            columns: [],
                            managed_viewset_kind: null,
                        })) as unknown as DataWarehouseSavedQuery[]
                )
                const databaseLogic = databaseTableListLogic.findMounted()!
                databaseLogic.actions.setConnection(scope)
                if (schemaFails) {
                    databaseLogic.actions.loadDatabaseFailure('Connection failed.')
                } else {
                    seedConnectionSchema({ tables: {}, joins: [] })
                }

                if (search) {
                    logic.actions.setSearchTerm(search)
                    await expectLogic(logic).toFinishAllListeners()
                    expect(logic.values.displayedTreeData.map((item) => item.name)).not.toContain('Views')
                }
                const viewsSection = logic.values.displayedTreeData.find((item) => item.name === 'Views')
                const viewNames: string[] = []
                const collect = (items: typeof logic.values.displayedTreeData): void =>
                    items.forEach((item) => {
                        if (item.record?.type === 'view') {
                            viewNames.push(item.name)
                        }
                        collect(item.children ?? [])
                    })
                collect(viewsSection?.children ?? [])
                expect(viewNames).toEqual(expectedViews)
                if (onlyTrino) {
                    expect(viewsSection?.children?.map((item) => item.name)).toEqual(['Empty folder'])
                }
            }
        )

        it('shows an empty native catalog without a source configuration link', () => {
            const databaseLogic = databaseTableListLogic.findMounted()!
            databaseLogic.actions.setConnection(MANAGED_TRINO_SCHEMA_SCOPE)
            seedConnectionSchema({ tables: {}, joins: [] })
            expect(logic.values.displayedTreeData.map((item) => item.name)).toEqual(['No queryable tables'])
        })

        it('hydrates a table restored as expanded in the displayed direct-connection tree', async () => {
            const databaseLogic = databaseTableListLogic.findMounted()!
            seedConnectionSchema({
                tables: {
                    'public.accounts': {
                        id: 'accounts',
                        name: 'public.accounts',
                        type: 'data_warehouse',
                        fields: {},
                        source: {
                            id: 'source-id',
                            status: 'Running',
                            source_type: 'Postgres',
                            prefix: '',
                            access_method: 'direct',
                        },
                    },
                },
                joins: [],
            } as any)
            databaseLogic.actions.setDatabaseFieldsComplete(false)
            ;(performQuery as jest.Mock).mockResolvedValueOnce({
                tables: {
                    'public.accounts': {
                        id: 'accounts',
                        name: 'public.accounts',
                        type: 'data_warehouse',
                        fields: {
                            id: { name: 'id', hogql_value: 'id', type: 'string', schema_valid: true },
                        },
                    },
                },
                joins: [],
            })

            logic.actions.setExpandedFolders(['schema-public', 'table-public.accounts'], 'source-id')
            await expectLogic(databaseLogic).toFinishAllListeners()

            expect(performQuery).toHaveBeenCalledWith(expect.objectContaining({ tables: ['public.accounts'] }))
            expect(databaseLogic.values.database?.tables['public.accounts'].fields).toHaveProperty('id')
        })
    })
})
