import { MOCK_DEFAULT_TEAM, MOCK_DEFAULT_USER } from '~/lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { getCurrentTeamIdOrNone, getCurrentUserIdOrNone } from 'lib/utils/getAppContext'
import { setOAuthContextIds } from 'lib/utils/oauthClient'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import {
    AccountsTableAccountField,
    AccountsTableAccountFieldOperator,
    AccountsTableAggregation,
    AccountsTableCustomPropertyOperator,
    AccountsTableThresholdOperator,
    type AccountsTableQuery,
    type AccountsTableQueryResponse,
    NodeKind,
} from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { PropertyFilterType, PropertyOperator, type UserBasicType, type UserType } from '~/types'

import {
    accountRelationshipDefinitionsList,
    accountsCustomPropertyValuesCreate,
    accountsPartialUpdate,
    accountsPresenceList,
    accountsRelationshipsCreate,
    accountsRelationshipsEndCreate,
    accountsRelationshipsList,
    customPropertyDefinitionsList,
} from 'products/customer_analytics/frontend/generated/api'
import type {
    AccountApi,
    AccountPresenceApi,
    AccountRelationshipApi,
    AccountRelationshipDefinitionApi,
    CustomPropertyDefinitionApi,
    CustomPropertySourceApi,
} from 'products/customer_analytics/frontend/generated/api.schemas'

import { ACCOUNTS_METRICS_DATA_NODE_KEY, ACCOUNTS_TABLE_DATA_NODE_KEY } from '../../constants'
import { customerAnalyticsSceneLogic } from '../../customerAnalyticsSceneLogic'
import {
    ACCOUNTS_DEFAULT_COLUMNS,
    ACCOUNTS_NAME_COLUMN,
    accountsColumnConfigLogic,
    customPropertyAlias,
    relationshipAlias,
} from './accountsColumnConfigLogic'
import {
    ACCOUNT_PRESENCE_REFRESH_INTERVAL_MS,
    accountsLogic,
    customPropertySavingKey,
    savingRoleKey,
    SEARCH_DEBOUNCE_MS,
} from './accountsLogic'
import { accountsOverviewTilesLogic } from './accountsOverviewTilesLogic'
import { AccountsEvents, DEFAULT_TILES } from './constants'

const assignedToFilterOf = (query: AccountsTableQuery | null): number[] | undefined =>
    query?.filters?.find((filter) => filter.kind === 'assigned_to')?.userIds

jest.mock('products/customer_analytics/frontend/generated/api', () => ({
    // Keep the real module for everything else — connected logics call other generated
    // functions on mount, and an absent export makes their loaders throw on every test.
    ...jest.requireActual('products/customer_analytics/frontend/generated/api'),
    accountRelationshipDefinitionsList: jest.fn(),
    customPropertyDefinitionsList: jest.fn(),
    accountsCustomPropertyValuesCreate: jest.fn(),
    accountsPartialUpdate: jest.fn(),
    accountsPresenceList: jest.fn(),
    accountsRelationshipsCreate: jest.fn(),
    accountsRelationshipsEndCreate: jest.fn(),
    accountsRelationshipsList: jest.fn(),
}))

const mockDefinitionsList = accountRelationshipDefinitionsList as jest.MockedFunction<
    typeof accountRelationshipDefinitionsList
>
const mockCustomPropertiesList = customPropertyDefinitionsList as jest.MockedFunction<
    typeof customPropertyDefinitionsList
>
const mockRelationshipsCreate = accountsRelationshipsCreate as jest.MockedFunction<typeof accountsRelationshipsCreate>
const mockRelationshipsEnd = accountsRelationshipsEndCreate as jest.MockedFunction<
    typeof accountsRelationshipsEndCreate
>
const mockRelationshipsList = accountsRelationshipsList as jest.MockedFunction<typeof accountsRelationshipsList>
const mockCustomPropertyValuesCreate = accountsCustomPropertyValuesCreate as jest.MockedFunction<
    typeof accountsCustomPropertyValuesCreate
>
const mockPartialUpdate = accountsPartialUpdate as jest.MockedFunction<typeof accountsPartialUpdate>
const mockAccountsPresenceList = accountsPresenceList as jest.MockedFunction<typeof accountsPresenceList>

const CSM_DEFINITION_ID = '11111111-2222-3333-4444-555555555555'
const AE_DEFINITION_ID = '66666666-7777-8888-9999-aaaaaaaaaaaa'
const OWNER_DEFINITION_ID = 'bbbbbbbb-cccc-dddd-eeee-ffffffffffff'
const CSM_COLUMN = `accounts.relationships.values.\`${CSM_DEFINITION_ID}\` AS ${relationshipAlias(CSM_DEFINITION_ID)}`
const AE_COLUMN = `accounts.relationships.values.\`${AE_DEFINITION_ID}\` AS ${relationshipAlias(AE_DEFINITION_ID)}`
const OWNER_COLUMN = `accounts.relationships.values.\`${OWNER_DEFINITION_ID}\` AS ${relationshipAlias(OWNER_DEFINITION_ID)}`
const CSM_ALIAS = relationshipAlias(CSM_DEFINITION_ID)
const AE_ALIAS = relationshipAlias(AE_DEFINITION_ID)
const OWNER_ALIAS = relationshipAlias(OWNER_DEFINITION_ID)
const TILE_FILTER = {
    tileId: 'tile-1',
    filter: {
        kind: 'custom_property' as const,
        definitionId: CSM_DEFINITION_ID,
        operator: AccountsTableCustomPropertyOperator.GreaterThan,
        values: [5],
    },
}

const ACCOUNT_ID = '0190da51-0b0e-7000-8000-000000000001'

const ACCOUNT_FILTERS = [
    {
        type: PropertyFilterType.Account as const,
        key: AccountsTableAccountField.IgnoredAt,
        label: 'Ignored at',
        operator: PropertyOperator.IsSet,
        value: null,
    },
    {
        type: PropertyFilterType.AccountCustomProperty as const,
        key: CSM_DEFINITION_ID,
        label: 'Health score',
        operator: PropertyOperator.GreaterThan,
        value: 5,
    },
    {
        type: PropertyFilterType.AccountRelationship as const,
        key: CSM_DEFINITION_ID,
        label: 'CSM',
        operator: PropertyOperator.Exact,
        value: [42],
    },
]

const CUSTOM_TILES = [{ id: 'tile-1', label: 'Accounts', metric: { type: 'count' as const } }]

const DEFINITIONS: AccountRelationshipDefinitionApi[] = [
    { id: CSM_DEFINITION_ID, name: 'CSM', description: null, is_single_holder: true, is_controlled: false },
    {
        id: AE_DEFINITION_ID,
        name: 'Account executive',
        description: null,
        is_single_holder: true,
        is_controlled: false,
    },
    { id: OWNER_DEFINITION_ID, name: 'Account owner', description: null, is_single_holder: true, is_controlled: false },
]

const buildRelationship = (overrides: Partial<AccountRelationshipApi> = {}): AccountRelationshipApi => ({
    id: 'rel-1',
    definition: DEFINITIONS[0],
    user: { id: 42, email: 'alex@example.com' },
    started_at: '2026-01-01T00:00:00Z',
    ended_at: null,
    source: null,
    ...overrides,
})

const buildAccount = (overrides: Partial<AccountApi> = {}): AccountApi => ({
    id: 'acc-1',
    name: 'Acme',
    tags: [],
    notebooks: [],
    ignored_at: null,
    created_at: '2026-01-01T00:00:00Z',
    created_by: null,
    updated_at: null,
    ...overrides,
})

const buildUser = (overrides: Partial<UserBasicType> = {}): UserBasicType =>
    ({
        id: 42,
        uuid: 'user-uuid-42',
        first_name: 'Alex',
        last_name: 'Mercer',
        email: 'alex@example.com',
        ...overrides,
    }) as UserBasicType

const createCustomPropertySource = (): CustomPropertySourceApi => ({
    id: 'source-1',
    definition: 'custom-property-1',
    key_column: 'external_id',
    consecutive_failures: 0,
    last_synced_at: null,
    last_sync_error: null,
    created_at: '2026-01-01T00:00:00Z',
    created_by: null,
    updated_at: null,
    sync_frequency_interval_seconds: null,
    next_sync_at: null,
    latest_run: null,
    external_data_source: null,
    table_name: null,
    saved_query_name: null,
})

const buildCustomPropertyDefinition = (
    overrides: Partial<CustomPropertyDefinitionApi> = {}
): CustomPropertyDefinitionApi => ({
    id: 'custom-property-1',
    name: 'Health score',
    key: null,
    display_type: 'number',
    is_canonical: false,
    source: null,
    references: [],
    has_workflow_reference: false,
    created_at: '2026-01-01T00:00:00Z',
    created_by: null,
    updated_at: null,
    ...overrides,
})

describe('accountsLogic', () => {
    let logic: ReturnType<typeof accountsLogic.build>

    beforeEach(async () => {
        window.POSTHOG_APP_CONTEXT = {
            ...window.POSTHOG_APP_CONTEXT,
            current_team: MOCK_DEFAULT_TEAM,
            current_user: MOCK_DEFAULT_USER,
        } as any
        initKeaTests()
        router.actions.push(urls.customerAnalyticsAccounts())
        jest.resetAllMocks()
        localStorage.clear()
        sessionStorage.clear()
        mockDefinitionsList.mockResolvedValue({ count: DEFINITIONS.length, results: DEFINITIONS })
        mockCustomPropertiesList.mockResolvedValue({ count: 0, results: [] })
        logic = accountsLogic()
        logic.mount()
        // Saved-view restoration has its own suite; these tests exercise the settled list.
        logic.actions.applyViewState(logic.values.viewState, { source: 'draft', columns: 'keep' })
        const config = accountsColumnConfigLogic.findMounted()!
        config.actions.hydrateTableDefinitions({
            kind: NodeKind.AccountsTableQuery,
            results: [],
            hasMore: false,
            limit: 100,
            offset: 0,
            columns: DEFINITIONS.map((definition) => ({ kind: 'relationship', definitionId: definition.id })),
            relationshipDefinitions: DEFINITIONS,
        })
        config.actions.loadRelationshipDefinitionsSuccess(DEFINITIONS)
        await expectLogic(accountsColumnConfigLogic.findMounted()!).toFinishAllListeners()
    })

    afterEach(() => {
        logic.unmount()
        localStorage.clear()
        sessionStorage.clear()
        jest.useRealTimers()
        resumeKeaLoadersErrors()
    })

    it('starts with empty filters', () => {
        expect(logic.values.searchQuery).toBe('')
        expect(logic.values.tagsFilter).toEqual([])
        expect(logic.values.assignmentStatus).toBe('all')
        expect(logic.values.assignedToFilter).toEqual([])
    })

    it('defaults to showing all accounts, omitting the assignment filter', () => {
        const filters = logic.values.accountsQuerySource?.filters ?? []
        expect(filters.some((filter) => filter.kind === 'assigned' || filter.kind === 'unassigned')).toBe(false)
    })

    it('runs the list and overview through typed Postgres queries', () => {
        const source = logic.values.accountsQuerySource as AccountsTableQuery
        expect(source.kind).toBe('AccountsTableQuery')
        expect(source.columns).toEqual([])
        expect(source.useDefaultColumns).toBe(true)
        expect(logic.values.metricsQuery).toMatchObject({
            kind: 'AccountsTableQuery',
            columns: [],
            metrics: [{ kind: 'count' }],
        })
    })

    it('keeps the DataTable on the typed source', () => {
        expect(logic.values.accountsDataTableQuery.source.kind).toBe('AccountsTableQuery')
        expect(logic.values.accountsDataTableQuery.columns).toEqual(logic.values.visibleColumnNames)
    })

    it('drops unsupported saved columns instead of falling back to HogQL', () => {
        accountsColumnConfigLogic
            .findMounted()!
            .actions.setSelectColumns([...logic.values.selectColumns, 'arbitrary_hogql()'])

        expect(logic.values.accountsQuerySource?.kind).toBe('AccountsTableQuery')
        expect(logic.values.accountsDataTableQuery.columns).not.toContain('arbitrary_hogql()')
    })

    it('removes unsupported operators while keeping unknown IDs for backend validation', () => {
        accountsColumnConfigLogic.findMounted()!.actions.loadCustomPropertyDefinitionsSuccess([
            {
                id: CSM_DEFINITION_ID,
                name: 'Plan',
                display_type: 'currency',
            } as CustomPropertyDefinitionApi,
        ])
        logic.actions.updateAccountFilters([
            {
                type: PropertyFilterType.AccountCustomProperty,
                key: CSM_DEFINITION_ID,
                operator: PropertyOperator.Regex,
                value: 'enterprise.*',
            },
        ])

        logic.actions.setAccountFilterGroups([
            [
                ACCOUNT_FILTERS[0],
                {
                    type: PropertyFilterType.AccountCustomProperty,
                    key: '99999999-9999-9999-9999-999999999999',
                    operator: PropertyOperator.Exact,
                    value: 'missing',
                },
            ],
        ])

        expect(logic.values.accountFilters).toEqual([])
        expect(logic.values.accountFilterGroups[0]).toHaveLength(2)
        expect(logic.values.activeFilterCount).toBe(1)
    })

    it('adds native account filters to the query and shareable view state', () => {
        logic.actions.updateAccountFilters([
            {
                type: PropertyFilterType.Account,
                key: AccountsTableAccountField.IgnoredAt,
                label: 'Ignored at',
                operator: PropertyOperator.IsSet,
                value: null,
            },
        ])

        expect(logic.values.accountsQuerySource?.filters).toContainEqual({
            kind: 'account_field',
            field: AccountsTableAccountField.IgnoredAt,
            operator: AccountsTableAccountFieldOperator.IsSet,
            values: [],
        })
        expect(logic.values.viewState.filters.customProperties).toEqual(logic.values.accountFilters)
    })

    it('captures native filter shape without its field or value', () => {
        const capture = jest.spyOn(posthog, 'capture').mockImplementation()

        logic.actions.updateAccountFilters([
            {
                type: PropertyFilterType.Account,
                key: AccountsTableAccountField.ExternalId,
                operator: PropertyOperator.Exact,
                value: 'private-value',
            },
        ])

        expect(capture).toHaveBeenCalledWith(AccountsEvents.FilterChanged, {
            filter_type: 'account_field',
            field_kind: 'account_field',
            operator: PropertyOperator.Exact,
            filter_count: 1,
            is_cleared: false,
            active_filter_count: 1,
        })
        expect(capture.mock.calls.at(-1)?.[1]).not.toHaveProperty('key')
        expect(capture.mock.calls.at(-1)?.[1]).not.toHaveProperty('value')
    })

    it('tracks edits to OR groups without tracking restored state', () => {
        const capture = jest.spyOn(posthog, 'capture').mockImplementation()
        logic.actions.setAccountFilters([ACCOUNT_FILTERS[0]])
        logic.actions.setAccountFilterGroups([[ACCOUNT_FILTERS[0]]])
        expect(capture).not.toHaveBeenCalledWith(AccountsEvents.FilterChanged, expect.anything())

        logic.actions.updateAccountFilterGroup(0, [ACCOUNT_FILTERS[1]])
        logic.actions.addAccountFilterGroup()
        logic.actions.removeAccountFilterGroup(1)

        expect(capture.mock.calls.filter(([event]) => event === AccountsEvents.FilterChanged)).toEqual([
            [AccountsEvents.FilterChanged, expect.objectContaining({ filter_type: 'or_group', group_count: 2 })],
            [AccountsEvents.FilterChanged, expect.objectContaining({ filter_type: 'or_group', group_count: 3 })],
            [AccountsEvents.FilterChanged, expect.objectContaining({ filter_type: 'or_group', group_count: 2 })],
        ])
    })

    it('setTagsFilter updates the reducer', () => {
        logic.actions.setTagsFilter(['enterprise'])
        expect(logic.values.tagsFilter).toEqual(['enterprise'])
    })

    it('setSearchQuery updates the reducer', () => {
        logic.actions.setSearchQuery('acme')
        expect(logic.values.searchQuery).toBe('acme')
    })

    it('setSearchInput updates the input immediately but defers the committed searchQuery', async () => {
        jest.useFakeTimers()
        logic.actions.setSearchInput('acme')
        expect(logic.values.searchInput).toBe('acme')
        // Debounced: the query-driving value is not committed synchronously.
        expect(logic.values.searchQuery).toBe('')
        await jest.advanceTimersByTimeAsync(SEARCH_DEBOUNCE_MS)
        expect(logic.values.searchQuery).toBe('acme')
    })

    it('starts table and overview queries without loading definition catalogs', () => {
        logic.unmount()
        logic = accountsLogic()
        logic.mount()
        logic.actions.setAwaitingSavedView(false)
        const tiles = accountsOverviewTilesLogic.findMounted()!
        const columnExpression = `toFloatOrNull(accounts.custom_properties.values.\`${CSM_DEFINITION_ID}\`)`
        tiles.actions.setTiles([
            { id: 'saved-total', label: 'Total', metric: { type: 'sum', columnExpression, columnLabel: 'Amount' } },
            {
                id: 'saved-threshold',
                label: 'Above threshold',
                metric: { type: 'count_threshold', columnExpression, columnLabel: 'Amount', operator: '>', value: 10 },
            },
        ])

        expect(logic.values.accountsQuerySource?.useDefaultColumns).toBe(true)
        expect(logic.values.metricsQuery?.metrics).toEqual([
            {
                kind: 'aggregate',
                aggregation: AccountsTableAggregation.Sum,
                column: { kind: 'custom_property', definitionId: CSM_DEFINITION_ID },
            },
            {
                kind: 'count_threshold',
                column: { kind: 'custom_property', definitionId: CSM_DEFINITION_ID },
                operator: AccountsTableThresholdOperator.GreaterThan,
                value: 10,
            },
        ])
        expect(mockDefinitionsList).not.toHaveBeenCalled()
        expect(mockCustomPropertiesList).not.toHaveBeenCalled()
    })

    it('hydrates defaults without changing the table or overview request', () => {
        const config = accountsColumnConfigLogic.findMounted()!
        config.actions.resetColumns()
        const beforeTable = logic.values.accountsQuerySource
        const beforeMetrics = logic.values.metricsQuery
        config.actions.hydrateTableDefinitions({
            kind: NodeKind.AccountsTableQuery,
            results: [],
            hasMore: false,
            limit: 100,
            offset: 0,
            columns: DEFINITIONS.map((definition) => ({ kind: 'relationship', definitionId: definition.id })),
            relationshipDefinitions: DEFINITIONS,
        })
        expect(logic.values.visibleColumnNames).toContain(relationshipAlias(CSM_DEFINITION_ID))
        expect(logic.values.accountsQuerySource).toEqual(beforeTable)
        expect(logic.values.metricsQuery).toEqual(beforeMetrics)
    })

    it.each([
        ['the user before the team', ['user', 'team']],
        ['the team before the user', ['team', 'user']],
    ])('waits for identity when %s resolves without bootstrap or OAuth helpers', async (_, arrivals) => {
        logic.actions.setSearchQuery('previous session edits')
        logic.unmount()
        window.POSTHOG_APP_CONTEXT = undefined
        setOAuthContextIds(null)
        teamLogic.actions.loadCurrentTeamSuccess(null)
        userLogic.actions.loadUserSuccess(null)
        sessionStorage.setItem(
            `customerAnalytics.accounts.viewDraft.${MOCK_DEFAULT_TEAM.id}.${MOCK_DEFAULT_USER.uuid}`,
            JSON.stringify({ filters: { search: 'stale storage' } })
        )
        expect(getCurrentTeamIdOrNone()).toBeNull()
        expect(getCurrentUserIdOrNone()).toBeNull()
        logic = accountsLogic()
        logic.mount()
        expect(logic.values.viewStateHydrated).toBe(false)
        expect(logic.values.accountsQuerySource).toBeNull()
        for (const arrival of arrivals) {
            if (arrival === 'user') {
                userLogic.actions.loadUserSuccess(MOCK_DEFAULT_USER)
            } else {
                teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
            }
            await expectLogic(logic).toFinishAllListeners()
        }
        expect(logic.values.viewStateHydrated).toBe(true)
        expect(logic.values.searchQuery).toBe('')
        logic.actions.setSearchQuery('private edits')
        const otherUser = { ...MOCK_DEFAULT_USER, uuid: 'other-user-uuid' }
        await expectLogic(logic, () => userLogic.actions.loadUserSuccess(otherUser)).toFinishAllListeners()
        expect(logic.values.searchQuery).toBe('')
        expect(logic.values.awaitingSavedView).toBe(true)
    })

    it('keeps active relationship filters when the catalog request fails', async () => {
        logic.unmount()
        silenceKeaLoadersErrors()
        mockDefinitionsList.mockRejectedValueOnce(new Error('network'))
        logic = accountsLogic()
        logic.mount()
        logic.actions.setAwaitingSavedView(false)
        const filter = {
            type: PropertyFilterType.AccountRelationship as const,
            key: CSM_DEFINITION_ID,
            operator: PropertyOperator.Exact,
            value: [42],
        }
        logic.actions.updateAccountFilters([filter])
        const config = accountsColumnConfigLogic.findMounted()!
        await expectLogic(config, () => config.actions.ensureDefinitionsLoaded()).toFinishAllListeners()
        expect(logic.values.accountFilters).toEqual([filter])
        expect(logic.values.accountsQuerySource?.filters).toContainEqual({
            kind: 'relationship',
            definitionId: CSM_DEFINITION_ID,
            operator: 'exact',
            userIds: [42],
        })
    })

    it('loads each complete catalog once when a picker needs it', async () => {
        logic.unmount()
        const first = buildCustomPropertyDefinition({ id: CSM_DEFINITION_ID, name: 'Plan' })
        const last = buildCustomPropertyDefinition({ id: AE_DEFINITION_ID, name: 'Renewal' })
        mockCustomPropertiesList.mockResolvedValue({ count: 2, next: null, results: [first, last] })
        logic = accountsLogic()
        logic.mount()
        const config = accountsColumnConfigLogic.findMounted()!
        expect(mockCustomPropertiesList).not.toHaveBeenCalled()
        await expectLogic(config, () => config.actions.showColumnConfigurator()).toFinishAllListeners()
        await expectLogic(config, () => config.actions.ensureDefinitionsLoaded()).toFinishAllListeners()
        expect(mockCustomPropertiesList).toHaveBeenCalledTimes(1)
        expect(mockCustomPropertiesList).toHaveBeenCalledWith(expect.any(String), { pagination: 'none' })
        expect(mockDefinitionsList).toHaveBeenCalledTimes(1)
        expect(mockDefinitionsList).toHaveBeenCalledWith(expect.any(String), { pagination: 'none' })
        expect(config.values.aliasToDefinition[customPropertyAlias(AE_DEFINITION_ID)]).toEqual(last)
    })

    it('hides a deleted saved column without changing the table request', () => {
        const config = accountsColumnConfigLogic.findMounted()!
        config.actions.restoreSelectColumns([
            'name',
            `accounts.custom_properties.values.\`${CSM_DEFINITION_ID}\` AS ${customPropertyAlias(CSM_DEFINITION_ID)}`,
        ])
        const request = logic.values.accountsQuerySource
        config.actions.hydrateTableDefinitions(
            {
                kind: NodeKind.AccountsTableQuery,
                results: [],
                hasMore: false,
                limit: 100,
                offset: 0,
                columns: [{ kind: 'account_field', field: AccountsTableAccountField.Name }],
                customPropertyDefinitions: [],
                relationshipDefinitions: [],
            },
            config.values.querySelectColumns
        )
        expect(logic.values.visibleColumnNames).toEqual(['name'])
        expect(logic.values.accountsQuerySource).toEqual(request)
    })

    it('keeps overview metrics off the list query', () => {
        expect(logic.values.accountsQuerySource?.metrics).toBeUndefined()
    })

    it('exposes overview metrics on a separate metrics-only query', () => {
        expect(logic.values.metricsQuery?.metrics).toEqual([{ kind: 'count' }])
        expect(logic.values.metricsQuery?.columns).toEqual([])
    })

    it('setAssignmentStatus drives the canonical status and its query filter', () => {
        logic.actions.setAssignmentStatus('unassigned')
        expect(logic.values.assignmentStatus).toBe('unassigned')
        expect(logic.values.accountsQuerySource?.filters).toContainEqual({ kind: 'unassigned' })

        logic.actions.setAssignmentStatus('assigned')
        expect(logic.values.assignmentStatus).toBe('assigned')
        expect(logic.values.accountsQuerySource?.filters).toContainEqual({ kind: 'assigned' })

        logic.actions.setAssignmentStatus('all')
        expect(logic.values.assignmentStatus).toBe('all')
        expect(
            (logic.values.accountsQuerySource?.filters ?? []).some(
                (filter) => filter.kind === 'assigned' || filter.kind === 'unassigned'
            )
        ).toBe(false)
    })

    describe('assignedTo filter and "my accounts" shortcut', () => {
        const CURRENT_USER_ID = 42

        beforeEach(() => {
            userLogic.actions.loadUserSuccess(buildUser({ id: CURRENT_USER_ID }) as unknown as UserType)
        })

        it('starts disabled and adds nothing to the query', () => {
            expect(logic.values.assignedToCurrentUser).toBe(false)
            expect(logic.values.assignedToFilter).toEqual([])
            expect(assignedToFilterOf(logic.values.accountsQuerySource)).toBeUndefined()
        })

        it('the "My accounts" checkbox resolves to the current user id', () => {
            logic.actions.setAssignedToCurrentUser(true)
            expect(logic.values.assignedToFilter).toEqual([CURRENT_USER_ID])
            expect(logic.values.assignedToCurrentUser).toBe(true)
            expect(assignedToFilterOf(logic.values.accountsQuerySource)).toEqual([CURRENT_USER_ID])
        })

        it('"My accounts" is checked only when the filter is exactly the current user', () => {
            logic.actions.setAssignedToFilter([CURRENT_USER_ID])
            expect(logic.values.assignedToCurrentUser).toBe(true)
            logic.actions.setAssignedToFilter([99])
            expect(logic.values.assignedToCurrentUser).toBe(false)
            logic.actions.setAssignedToFilter([CURRENT_USER_ID, 99])
            expect(logic.values.assignedToCurrentUser).toBe(false)
        })

        it('toggling the checkbox off restores all assignment statuses', () => {
            logic.actions.setAssignedToCurrentUser(true)
            logic.actions.setAssignedToCurrentUser(false)
            expect(logic.values.assignmentStatus).toBe('all')
            expect(logic.values.assignedToFilter).toEqual([])
            expect(assignedToFilterOf(logic.values.accountsQuerySource)).toBeUndefined()
            expect(logic.values.accountsQuerySource?.filters).not.toContainEqual({ kind: 'assigned' })
        })

        it('the Assigned to picker accepts explicit ids', () => {
            logic.actions.setAssignedToFilter([7, 9])
            expect(logic.values.assignedToFilter).toEqual([7, 9])
            expect(assignedToFilterOf(logic.values.accountsQuerySource)).toEqual([7, 9])
        })

        it('counts toward activeFilterCount', () => {
            expect(logic.values.activeFilterCount).toBe(0)
            logic.actions.setAssignedToFilter([7])
            expect(logic.values.activeFilterCount).toBe(1)
        })

        it('selecting users forces the assigned status', async () => {
            logic.actions.setAssignmentStatus('unassigned')
            logic.actions.setAssignedToFilter([7])
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.assignedToFilter).toEqual([7])
            expect(logic.values.assignmentStatus).toBe('assigned')
        })

        it('leaving the assigned status clears the assigned-to filter', async () => {
            logic.actions.setAssignedToFilter([7])
            logic.actions.setAssignmentStatus('unassigned')
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.assignmentStatus).toBe('unassigned')
            expect(logic.values.assignedToFilter).toEqual([])
        })

        it('keeps concrete assignee IDs in memory without writing URL snapshots', async () => {
            await expectLogic(logic, () => logic.actions.setAssignedToCurrentUser(true)).toFinishAllListeners()
            expect(logic.values.viewState.filters.assignedTo).toEqual([CURRENT_USER_ID])
            expect(router.values.hashParams.view).toBeUndefined()
            expect(router.values.searchParams.view).toBeUndefined()
        })

        it('restores the assigned-to filter from the view hash, independent of the viewer', async () => {
            // A link shared by user 7 resolves to user 7's accounts for everyone —
            // the checkbox is unchecked (not the current user) but the filter applies.
            router.actions.push(urls.customerAnalyticsAccounts(), {}, { view: { assignedTo: [7] } })
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.assignedToFilter).toEqual([7])
            expect(logic.values.assignedToCurrentUser).toBe(false)
            expect(assignedToFilterOf(logic.values.accountsQuerySource)).toEqual([7])
        })

        it('restores a legacy mine=true link as the current user', async () => {
            router.actions.push(urls.customerAnalyticsAccounts(), {}, { view: { mine: true } })
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.assignedToFilter).toEqual([CURRENT_USER_ID])
            expect(logic.values.assignedToCurrentUser).toBe(true)
        })

        describe('independent My accounts filters', () => {
            beforeEach(() => customerAnalyticsSceneLogic.mount())
            afterEach(() => customerAnalyticsSceneLogic.unmount())

            it.each([false, true])(
                'keeps the Notes preference at %s when Accounts filters change',
                async (notesMine) => {
                    customerAnalyticsSceneLogic.actions.setMineOnly(notesMine)
                    logic.actions.setAssignedToCurrentUser(true)
                    await expectLogic(logic).toFinishAllListeners()
                    expect(customerAnalyticsSceneLogic.values.mineOnly).toBe(notesMine)

                    logic.actions.setAssignedToCurrentUser(false)
                    logic.actions.setAssignedToFilter([7])
                    await expectLogic(logic).toFinishAllListeners()
                    expect(customerAnalyticsSceneLogic.values.mineOnly).toBe(notesMine)
                    expect(logic.values.assignedToFilter).toEqual([7])
                }
            )

            it.each([false, true])(
                'discards Accounts My accounts=%s after visiting Notes without importing its preference',
                async (accountsMine) => {
                    logic.actions.setAssignedToCurrentUser(accountsMine)
                    logic.actions.setSearchQuery('keep search')
                    logic.unmount()
                    router.actions.push(urls.customerAnalyticsNotes())
                    customerAnalyticsSceneLogic.actions.setMineOnly(!accountsMine)
                    router.actions.push(urls.customerAnalyticsAccounts())
                    logic = accountsLogic()
                    logic.mount()
                    await expectLogic(logic).toFinishAllListeners()

                    expect(logic.values.assignedToFilter).toEqual([])
                    expect(logic.values.assignmentStatus).toBe('all')
                    expect(logic.values.searchQuery).toBe('')
                    expect(customerAnalyticsSceneLogic.values.mineOnly).toBe(!accountsMine)
                }
            )

            it('does not import Notes changes while the Accounts logic remains mounted', async () => {
                logic.actions.setAssignedToFilter([7])
                router.actions.push(urls.customerAnalyticsNotes())
                customerAnalyticsSceneLogic.actions.setMineOnly(true)
                customerAnalyticsSceneLogic.actions.setMineOnly(false)
                router.actions.push(urls.customerAnalyticsAccounts())
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.assignedToFilter).toEqual([])
                expect(logic.values.assignmentStatus).toBe('all')
            })

            it('discards unsaved My accounts when navigating to the bare list URL', async () => {
                logic.actions.setAssignedToCurrentUser(true)
                router.actions.push(urls.customerAnalytics())
                router.actions.push(urls.customerAnalyticsAccounts())
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.assignedToFilter).toEqual([])
                expect(logic.values.assignmentStatus).toBe('all')
                expect(customerAnalyticsSceneLogic.values.mineOnly).toBe(false)
            })

            it('the user resolving does not override an explicit assigned-to from the URL', async () => {
                router.actions.push(urls.customerAnalyticsAccounts(), {}, { view: { assignedTo: [7] } })
                await expectLogic(logic).toFinishAllListeners()
                userLogic.actions.loadUserSuccess(buildUser({ id: CURRENT_USER_ID }) as unknown as UserType)
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.assignedToFilter).toEqual([7])
            })
        })
    })

    describe('account presence', () => {
        const responseWithAccount = (): AccountsTableQueryResponse => ({
            kind: NodeKind.AccountsTableQuery,
            results: [
                {
                    id: ACCOUNT_ID,
                    name: 'Acme',
                    accountFields: {},
                    relationships: {},
                    customProperties: {},
                    customPropertyHistory: {},
                    noteCount: 0,
                },
            ],
            hasMore: false,
            limit: 100,
            offset: 0,
        })
        const responsePayload = {
            overrideQuery: undefined,
            pollOnly: true,
            queryId: 'presence-request',
            refresh: undefined,
        }

        it('refreshes presence while account rows remain loaded', async () => {
            jest.useFakeTimers()
            mockAccountsPresenceList.mockResolvedValue([
                { account_id: ACCOUNT_ID, viewers: [{ user_id: 1, display_name: 'Alex Rivera' }] },
            ])

            await expectLogic(logic, () => {
                logic.actions.listLoadDataSuccess(responseWithAccount(), responsePayload)
            }).toFinishAllListeners()

            expect(logic.values.accountPresenceByAccountId[ACCOUNT_ID]).toHaveLength(1)

            mockAccountsPresenceList.mockResolvedValue([])
            await jest.advanceTimersByTimeAsync(ACCOUNT_PRESENCE_REFRESH_INTERVAL_MS)
            await expectLogic(logic).toFinishAllListeners()

            expect(mockAccountsPresenceList).toHaveBeenCalledTimes(2)
            expect(logic.values.accountPresenceByAccountId).toEqual({})
        })

        it('ignores an in-flight response after the account list becomes empty', async () => {
            let resolvePresence!: (presence: AccountPresenceApi[]) => void
            mockAccountsPresenceList.mockImplementationOnce(
                () =>
                    new Promise((resolve) => {
                        resolvePresence = resolve
                    })
            )

            logic.actions.loadAccountPresence([ACCOUNT_ID])
            logic.actions.loadAccountPresence([])
            resolvePresence([{ account_id: ACCOUNT_ID, viewers: [{ user_id: 1, display_name: 'Alex Rivera' }] }])
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.accountPresenceByAccountId).toEqual({})
        })
    })

    describe('sortOrder', () => {
        const response = (hasMore: boolean): AccountsTableQueryResponse => ({
            kind: NodeKind.AccountsTableQuery,
            results: [],
            hasMore,
            limit: 100,
            offset: 0,
        })

        const receiveResponse = (queryId: string, hasMore: boolean): void => {
            logic.actions.listLoadData(undefined, queryId)
            logic.actions.listLoadDataSuccess(response(hasMore), {
                overrideQuery: undefined,
                pollOnly: true,
                queryId,
                refresh: undefined,
            })
        }

        it('uses the requested server sort until the first response confirms pagination', () => {
            logic.actions.toggleSort('notebook_count')
            const initialQuery = logic.values.accountsQuerySource

            expect(logic.values.listDataCompleteness).toBe('unknown')
            expect(initialQuery?.sort).toEqual({ column: { kind: 'note_count' }, direction: 'asc' })
            expect(logic.values.sortedRowsTransformer).toBeUndefined()

            receiveResponse('paginated-request', true)

            expect(logic.values.listDataCompleteness).toBe('paginated')
            expect(logic.values.accountsQuerySource).toBe(initialQuery)
            expect(logic.values.sortedRowsTransformer).toBeUndefined()

            logic.actions.toggleSort('notebook_count')
            expect(logic.values.accountsQuerySource?.sort).toEqual({
                column: { kind: 'note_count' },
                direction: 'desc',
            })
        })

        it('keeps the completed request query stable while sorting its rows in the browser', () => {
            logic.actions.toggleSort('notebook_count')
            const completedQuery = logic.values.accountsQuerySource
            receiveResponse('complete-request', false)

            expect(logic.values.listDataCompleteness).toBe('complete')
            expect(logic.values.accountsQuerySource).toBe(completedQuery)
            expect(logic.values.sortedRowsTransformer).toEqual(expect.any(Function))

            logic.actions.toggleSort('notebook_count')
            const rows = [1, 2].map((noteCount) => ({
                result: {
                    id: `account-${noteCount}`,
                    name: `Account ${noteCount}`,
                    accountFields: {},
                    relationships: {},
                    customProperties: {},
                    customPropertyHistory: {},
                    noteCount,
                },
            }))

            expect(logic.values.accountsQuerySource).toBe(completedQuery)
            expect(logic.values.accountsQuerySource?.sort).toEqual({
                column: { kind: 'note_count' },
                direction: 'asc',
            })
            expect(logic.values.sortedRowsTransformer?.(rows)).toEqual([rows[1], rows[0]])

            logic.actions.toggleSort('notebook_count')
            expect(logic.values.accountsQuerySource?.sort).toBeUndefined()
            expect(logic.values.sortedRowsTransformer).toBeUndefined()
        })

        it('replaces a removed pinned server sort with the active client sort', async () => {
            logic.actions.setSortOrder({ column: 'notebook_count', direction: 'asc' })
            receiveResponse('complete-request', false)
            logic.actions.setSortOrder({ column: relationshipAlias(CSM_DEFINITION_ID), direction: 'asc' })

            expect(logic.values.serverSortOrder).toEqual({ column: 'notebook_count', direction: 'asc' })

            await expectLogic(logic, () => {
                accountsColumnConfigLogic
                    .findMounted()!
                    .actions.unselectColumn('accounts.notebooks.count AS notebook_count')
            }).toFinishAllListeners()

            expect(logic.values.visibleColumnNames).not.toContain('notebook_count')
            expect(logic.values.sortOrder).toEqual({ column: relationshipAlias(CSM_DEFINITION_ID), direction: 'asc' })
            expect(logic.values.serverSortOrder).toEqual({
                column: relationshipAlias(CSM_DEFINITION_ID),
                direction: 'asc',
            })
            expect(logic.values.accountsQuerySource?.sort).toEqual({
                column: { kind: 'relationship', definitionId: CSM_DEFINITION_ID },
                direction: 'asc',
            })
        })

        it('tracks completeness per filter set and ignores stale responses', () => {
            logic.actions.setSortOrder({ column: 'notebook_count', direction: 'asc' })
            receiveResponse('initial-small-request', false)
            expect(logic.values.listDataCompleteness).toBe('complete')

            logic.actions.setSearchQuery('large set')
            logic.actions.listLoadData(undefined, 'stale-large-request')
            logic.actions.setSearchQuery('latest large set')
            logic.actions.listLoadData(undefined, 'latest-large-request')
            logic.actions.listLoadDataSuccess(response(false), {
                overrideQuery: undefined,
                pollOnly: true,
                queryId: 'stale-large-request',
                refresh: undefined,
            })
            expect(logic.values.listDataCompleteness).toBe('unknown')

            logic.actions.listLoadDataSuccess(response(true), {
                overrideQuery: undefined,
                pollOnly: true,
                queryId: 'latest-large-request',
                refresh: undefined,
            })
            expect(logic.values.listDataCompleteness).toBe('paginated')

            dataNodeLogic
                .findMounted({ key: ACCOUNTS_TABLE_DATA_NODE_KEY })!
                .actions.loadNextDataSuccess(response(false))
            expect(logic.values.listDataCompleteness).toBe('paginated')
            expect(logic.values.accountsQuerySource?.sort).toEqual({
                column: { kind: 'note_count' },
                direction: 'asc',
            })

            logic.actions.setSearchQuery('small set')
            expect(logic.values.listDataCompleteness).toBe('unknown')
            receiveResponse('next-small-request', false)
            expect(logic.values.listDataCompleteness).toBe('complete')
        })
    })

    describe('selectColumns', () => {
        it('defaults to the base columns plus one column per definition, name column included', () => {
            const config = accountsColumnConfigLogic.findMounted()
            expect(config?.values.selectColumns).toEqual([
                ...ACCOUNTS_DEFAULT_COLUMNS,
                CSM_COLUMN,
                AE_COLUMN,
                OWNER_COLUMN,
            ])
            expect(config?.values.selectColumns).toContain(ACCOUNTS_NAME_COLUMN)
        })

        it('sends saved relationship IDs without waiting for catalogs', () => {
            const config = accountsColumnConfigLogic.findMounted()!
            config.actions.restoreSelectColumns(['name', CSM_COLUMN, AE_COLUMN, OWNER_COLUMN])
            expect(logic.values.accountsQuerySource?.columns).toEqual([
                { kind: 'account_field', field: 'name' },
                { kind: 'relationship', definitionId: CSM_DEFINITION_ID },
                { kind: 'relationship', definitionId: AE_DEFINITION_ID },
                { kind: 'relationship', definitionId: OWNER_DEFINITION_ID },
            ])
        })

        it('omits missing relationships from resolved default columns', () => {
            const config = accountsColumnConfigLogic.findMounted()!
            config.actions.hydrateTableDefinitions({
                kind: NodeKind.AccountsTableQuery,
                results: [],
                hasMore: false,
                limit: 100,
                offset: 0,
                columns: [],
                relationshipDefinitions: [],
            })
            expect(logic.values.accountsQuerySource?.columns).toEqual([])
            expect(logic.values.visibleColumnNames).toEqual([ACCOUNTS_NAME_COLUMN, 'tag_names', 'notebook_count'])
        })

        it('materializes pristine defaults from the table response', () => {
            const config = accountsColumnConfigLogic.findMounted()!
            const relationships = [
                ...DEFINITIONS,
                {
                    id: 'def-os',
                    name: 'Onboarding specialist',
                    description: null,
                    is_single_holder: true,
                    is_controlled: false,
                },
            ]
            config.actions.hydrateTableDefinitions({
                kind: NodeKind.AccountsTableQuery,
                results: [],
                hasMore: false,
                limit: 100,
                offset: 0,
                columns: relationships.map((definition) => ({ kind: 'relationship', definitionId: definition.id })),
                relationshipDefinitions: relationships,
            })
            expect(config.values.selectColumns).toEqual([
                ...ACCOUNTS_DEFAULT_COLUMNS,
                CSM_COLUMN,
                AE_COLUMN,
                OWNER_COLUMN,
                `accounts.relationships.values.\`def-os\` AS ${relationshipAlias('def-os')}`,
            ])
        })

        it('leaves customized columns alone when definitions load', () => {
            const config = accountsColumnConfigLogic.findMounted()!
            config.actions.setSelectColumns([ACCOUNTS_NAME_COLUMN, CSM_COLUMN])
            config.actions.loadRelationshipDefinitionsSuccess([
                ...DEFINITIONS,
                {
                    id: 'def-os',
                    name: 'Onboarding specialist',
                    description: null,
                    is_single_holder: true,
                    is_controlled: false,
                },
            ])
            expect(config.values.selectColumns).toEqual([ACCOUNTS_NAME_COLUMN, CSM_COLUMN])
        })

        it('refuses to remove the name column via unselectColumn', () => {
            const config = accountsColumnConfigLogic.findMounted()
            config?.actions.unselectColumn(ACCOUNTS_NAME_COLUMN)
            expect(config?.values.selectColumns).toContain(ACCOUNTS_NAME_COLUMN)
        })

        it('re-inserts the name column when setSelectColumns omits it', () => {
            const config = accountsColumnConfigLogic.findMounted()
            config?.actions.setSelectColumns([CSM_COLUMN, AE_COLUMN])
            expect(config?.values.selectColumns).toEqual([ACCOUNTS_NAME_COLUMN, CSM_COLUMN, AE_COLUMN])
        })

        it('keeps user ordering when setSelectColumns already contains name', () => {
            const config = accountsColumnConfigLogic.findMounted()
            config?.actions.setSelectColumns([CSM_COLUMN, ACCOUNTS_NAME_COLUMN, AE_COLUMN])
            expect(config?.values.selectColumns).toEqual([CSM_COLUMN, ACCOUNTS_NAME_COLUMN, AE_COLUMN])
        })
    })

    describe('legacy URLs and session edits', () => {
        it('keeps active filters in memory without persisting snapshots', async () => {
            await expectLogic(logic, () => {
                logic.actions.setSearchQuery('acme')
                logic.actions.setTagsFilter(['enterprise'])
                logic.actions.setAssignedToFilter([7])
                logic.actions.setSortOrder({ column: 'name', direction: 'desc' })
                logic.actions.setTileFilter(TILE_FILTER)
            }).toFinishAllListeners()

            expect(logic.values.viewState.filters).toMatchObject({
                search: 'acme',
                tags: ['enterprise'],
                assignedTo: [7],
                tileFilter: TILE_FILTER,
            })
            expect(router.values.hashParams.view).toBeUndefined()
            expect(router.values.searchParams.view).toBeUndefined()
            expect(sessionStorage.length).toBe(0)
        })

        it('reads a legacy hash without a status field as assigned-only', async () => {
            router.actions.push(urls.customerAnalyticsAccounts(), {}, { view: { tags: ['enterprise'] } })
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.assignmentStatus).toBe('assigned')
            expect(logic.values.accountsQuerySource?.filters).toContainEqual({ kind: 'assigned' })
        })

        it('keeps the hash empty for the default view', async () => {
            await expectLogic(logic, () => {
                logic.actions.setTagsFilter(['enterprise'])
                logic.actions.setTagsFilter([])
            }).toFinishAllListeners()

            expect(router.values.hashParams.view).toBeUndefined()
        })

        it('discards filters, sort, and tiles on browser Back without the account return token', async () => {
            const tileFilter = TILE_FILTER
            const view = {
                search: 'beta',
                assignedTo: [7],
                sort: { column: 'name', direction: 'desc' as const },
                tileFilter,
            }
            router.actions.push(urls.customerAnalyticsAccounts(), {}, { view })
            await expectLogic(logic).toFinishAllListeners()
            const listLocation = router.values.currentLocation
            logic.actions.setTiles(CUSTOM_TILES)

            router.actions.push(urls.customerAnalyticsAccount(ACCOUNT_ID, 'usage'))
            await expectLogic(logic).toFinishAllListeners()
            router.actions.locationChanged({
                ...listLocation,
                url: `${listLocation.pathname}${listLocation.search}${listLocation.hash}`,
                method: 'POP',
            })
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.searchQuery).toBe('')
            expect(logic.values.searchInput).toBe('')
            expect(logic.values.assignedToFilter).toEqual([])
            expect(logic.values.sortOrder).toBeNull()
            expect(logic.values.tileFilter).toBeNull()
            expect(logic.values.tiles).toEqual(DEFAULT_TILES)
        })

        it.each(['name', CSM_ALIAS])(
            'discards the %s sort on browser Back without a return token while columns load',
            async (column) => {
                logic.actions.setSortOrder({ column, direction: 'desc' })
                const listLocation = router.values.currentLocation
                router.actions.push(urls.customerAnalyticsAccount(ACCOUNT_ID))
                logic.unmount()

                let resolveDefinitions!: (value: { count: number; results: AccountRelationshipDefinitionApi[] }) => void
                mockDefinitionsList.mockReturnValue(new Promise((resolve) => (resolveDefinitions = resolve)))
                router.actions.locationChanged({
                    ...listLocation,
                    url: `${listLocation.pathname}${listLocation.search}${listLocation.hash}`,
                    method: 'POP',
                })
                logic = accountsLogic()
                logic.mount()
                expect(logic.values.sortOrder).toBeNull()

                resolveDefinitions({ count: DEFINITIONS.length, results: DEFINITIONS })
                await expectLogic(accountsColumnConfigLogic.findMounted()!).toFinishAllListeners()
                expect(logic.values.sortOrder).toBeNull()
                expect(logic.values.listDataCompleteness).toBe('unknown')
                expect(logic.values.sortedRowsTransformer).toBeUndefined()
                expect(logic.values.accountsQuerySource).toBeNull()
            }
        )

        it('coerces a malformed scalar assignedTo from the view hash into an array', async () => {
            // normalizeRoleFilter defends the array-shaped filter against a stray
            // scalar in the hash (hand-edited or stale link) so .length/.map stay safe.
            router.actions.push(urls.customerAnalyticsAccounts(), {}, { view: { assignedTo: 7 } })
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.assignedToFilter).toEqual([7])
        })

        it('translates restored URL state into the Postgres query', async () => {
            router.actions.push(
                urls.customerAnalyticsAccounts(),
                {},
                {
                    view: {
                        search: 'acme',
                        tags: ['enterprise'],
                        assignedTo: [7],
                        columns: [ACCOUNTS_NAME_COLUMN, CSM_COLUMN],
                        customProperties: [
                            {
                                type: PropertyFilterType.Account,
                                key: AccountsTableAccountField.Name,
                                operator: PropertyOperator.IsSet,
                                value: null,
                            },
                        ],
                        filterGroups: [
                            [
                                {
                                    type: PropertyFilterType.Account,
                                    key: AccountsTableAccountField.ExternalId,
                                    operator: PropertyOperator.IsSet,
                                    value: null,
                                },
                            ],
                        ],
                    },
                }
            )
            await expectLogic(logic).toFinishAllListeners()

            const source = logic.values.accountsQuerySource as AccountsTableQuery
            expect(source.kind).toBe('AccountsTableQuery')
            expect(source.columns).toEqual([
                { kind: 'account_field', field: 'name' },
                { kind: 'relationship', definitionId: CSM_DEFINITION_ID },
            ])
            expect(source.filters).toEqual([
                { kind: 'search', query: 'acme' },
                { kind: 'tags', tagNames: ['enterprise'] },
                { kind: 'assigned_to', userIds: [7] },
            ])
            expect(source.filterGroups).toEqual([
                [{ kind: 'account_field', field: 'name', operator: 'is_set', values: [] }],
                [{ kind: 'account_field', field: 'external_id', operator: 'is_set', values: [] }],
            ])
        })

        it('restores columns from the view hash param', async () => {
            router.actions.push(
                urls.customerAnalyticsAccounts(),
                {},
                {
                    view: { columns: [ACCOUNTS_NAME_COLUMN, CSM_COLUMN] },
                }
            )
            await expectLogic(logic).toFinishAllListeners()

            const config = accountsColumnConfigLogic.findMounted()
            expect(config?.values.selectColumns).toEqual([ACCOUNTS_NAME_COLUMN, CSM_COLUMN])
        })

        it.each([
            ['a mounted list', false],
            ['a remounted list', true],
            ['a remounted account detail', 'detail'],
        ])('discards unsaved settings on a plain return URL through %s', async (_, remountOnDetail) => {
            mockCustomPropertiesList.mockResolvedValue({
                count: 1,
                results: [buildCustomPropertyDefinition({ id: CSM_DEFINITION_ID })],
            })
            accountsColumnConfigLogic
                .findMounted()!
                .actions.loadCustomPropertyDefinitionsSuccess([
                    buildCustomPropertyDefinition({ id: CSM_DEFINITION_ID }),
                ])
            const columnConfig = accountsColumnConfigLogic.findMounted()!
            columnConfig.actions.setSelectColumns([ACCOUNTS_NAME_COLUMN, CSM_COLUMN])
            columnConfig.actions.moveColumn(0, 1)
            columnConfig.actions.setColumnDisplay(CSM_DEFINITION_ID, { mode: 'sparkline', window_days: 30 })
            logic.actions.setSearchQuery('draft search')
            logic.actions.setTagsFilter(['enterprise'])
            logic.actions.setAssignedToFilter([7])
            logic.actions.updateAccountFilters(ACCOUNT_FILTERS)
            logic.actions.setSortOrder({ column: relationshipAlias(CSM_DEFINITION_ID), direction: 'desc' })
            const overviewTiles = accountsOverviewTilesLogic.findMounted()!
            overviewTiles.actions.addTile(CUSTOM_TILES[0])
            overviewTiles.actions.moveTile(0, 1)
            logic.actions.setTileFilter(TILE_FILTER)
            await expectLogic(logic).toFinishAllListeners()
            router.actions.push(urls.customerAnalyticsAccount(ACCOUNT_ID, 'usage'))
            await expectLogic(logic).toFinishAllListeners()
            if (remountOnDetail) {
                logic.unmount()
                logic = accountsLogic()
            }
            if (remountOnDetail === 'detail') {
                logic.mount()
                await expectLogic(accountsColumnConfigLogic.findMounted()!).toFinishAllListeners()
            }
            router.actions.push(urls.customerAnalyticsAccounts())
            if (remountOnDetail === true) {
                logic.mount()
            }
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.viewState.filters).toEqual({
                search: '',
                assignmentStatus: 'all',
                assignedTo: [],
                tags: [],
                tileFilter: null,
                customProperties: [],
                filterGroups: [],
            })
            expect(logic.values.sortOrder).toBeNull()
            expect(logic.values.columnDisplay).toEqual({})
            expect(logic.values.selectColumns).toEqual(logic.values.defaultSelectColumns)

            logic.actions.setTagsFilter(['renewal'])
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.tagsFilter).toEqual(['renewal'])
            expect(router.values.hashParams.view).toBeUndefined()
            expect(router.values.searchParams.view).toBeUndefined()
            expect(sessionStorage.length).toBe(0)
        })

        it.each([
            ['an empty shared view', {}, '', 'all'],
            ['a populated shared view', { search: 'shared', assignmentStatus: 'all' }, 'shared', 'all'],
        ])('uses %s instead of session edits and keeps it in memory', async (_, sharedView, search, status) => {
            logic.actions.setSearchQuery('draft')
            logic.actions.setSelectColumns([ACCOUNTS_NAME_COLUMN, CSM_COLUMN])
            logic.actions.setAssignedToFilter([7])
            await expectLogic(logic).toFinishAllListeners()
            logic.unmount()

            const customerAnalyticsScene = customerAnalyticsSceneLogic()
            customerAnalyticsScene.mount()
            customerAnalyticsScene.actions.setMineOnly(true)
            router.actions.push(urls.customerAnalyticsAccounts(), {}, { view: sharedView })
            logic = accountsLogic()
            const capture = jest.spyOn(posthog, 'capture').mockImplementation()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.searchQuery).toBe(search)
            expect(logic.values.assignmentStatus).toBe(status)
            expect(logic.values.assignedToFilter).toEqual([])
            expect(logic.values.selectColumns).toEqual(logic.values.defaultSelectColumns)
            expect(
                capture.mock.calls.some(([event]) =>
                    [
                        AccountsEvents.FilterChanged,
                        AccountsEvents.OverviewTilesEdited,
                        AccountsEvents.Searched,
                        AccountsEvents.Sorted,
                    ].some((interactionEvent) => interactionEvent === event)
                )
            ).toBe(false)

            logic.unmount()
            router.actions.push(urls.customerAnalyticsAccounts())
            logic = accountsLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.searchQuery).toBe('')
            expect(logic.values.assignmentStatus).toBe('all')
            expect(logic.values.assignedToFilter).toEqual([])
            customerAnalyticsScene.unmount()
        })

        it('does not let a pending search overwrite a shared view restored from browser navigation', async () => {
            jest.useFakeTimers()
            logic.actions.setSearchInput('stale search')
            router.actions.push(urls.customerAnalyticsAccounts(), {}, { view: { search: 'shared search' } })
            await jest.advanceTimersByTimeAsync(SEARCH_DEBOUNCE_MS)
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.searchQuery).toBe('shared search')
            expect(logic.values.searchInput).toBe('shared search')
        })
    })

    it('opens an account detail route without changing list filters', () => {
        logic.actions.setAccountFilters([ACCOUNT_FILTERS[0]])
        logic.actions.setAccountFilterGroups([[ACCOUNT_FILTERS[0]]])

        logic.actions.openAccount('0190da51-0b0e-7000-8000-000000000001', 'usage')

        expect(router.values.location.pathname).toBe(
            urls.currentProject(urls.customerAnalyticsAccount('0190da51-0b0e-7000-8000-000000000001', 'usage'))
        )
        expect(logic.values.accountFilters).toEqual([ACCOUNT_FILTERS[0]])
        expect(logic.values.accountFilterGroups).toEqual([[ACCOUNT_FILTERS[0]]])
    })

    describe('updateAccountCustomProperty', () => {
        it.each([42, 0, false, null])('writes %s and masks stale query data with the saved value', async (value) => {
            const definition = buildCustomPropertyDefinition()
            const capture = jest.spyOn(posthog, 'capture').mockImplementation()
            mockCustomPropertyValuesCreate.mockResolvedValue({
                id: 'value-1',
                account_id: 'acc-1',
                definition_id: definition.id,
                value: value ?? 42,
                created_at: '2026-01-01T00:00:00Z',
                created_by_id: 1,
            })

            logic.actions.updateAccountCustomProperty('acc-1', definition, value)

            expect(logic.values.customPropertyOverrides[customPropertySavingKey('acc-1', definition.id)]).toBe(value)

            await expectLogic(logic).toFinishAllListeners()

            expect(mockCustomPropertyValuesCreate).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), 'acc-1', {
                definition: definition.id,
                value,
            })
            expect(
                logic.values.customPropertyOverrides[customPropertySavingKey('acc-1', definition.id)]
            ).toBeUndefined()
            expect(logic.values.isCustomPropertySaving('acc-1', definition.id)).toBe(false)
            expect(capture).toHaveBeenCalledWith(AccountsEvents.CustomPropertyUpdated, {
                display_type: 'number',
                workflow_reference: false,
            })
        })

        it('blocks duplicate clear requests while a write is pending', async () => {
            const definition = buildCustomPropertyDefinition()
            let finishWrite!: (value: Awaited<ReturnType<typeof accountsCustomPropertyValuesCreate>>) => void
            mockCustomPropertyValuesCreate.mockImplementationOnce(
                () =>
                    new Promise<Awaited<ReturnType<typeof accountsCustomPropertyValuesCreate>>>(
                        (resolve) => (finishWrite = resolve)
                    )
            )

            logic.actions.updateAccountCustomProperty('acc-1', definition, null)
            logic.actions.updateAccountCustomProperty('acc-1', definition, null)

            expect(mockCustomPropertyValuesCreate).toHaveBeenCalledTimes(1)
            expect(logic.values.isCustomPropertySaving('acc-1', definition.id)).toBe(true)
            expect(logic.values.customPropertyOverrides[customPropertySavingKey('acc-1', definition.id)]).toBeNull()

            finishWrite({
                id: 'value-1',
                account_id: 'acc-1',
                definition_id: definition.id,
                value: 42,
                created_at: '2026-01-01T00:00:00Z',
                created_by_id: 1,
            })
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.isCustomPropertySaving('acc-1', definition.id)).toBe(false)
        })

        it('clears only refreshed overrides when the refresh of an earlier write lands during a pending write', async () => {
            const saved = buildCustomPropertyDefinition()
            const pending = buildCustomPropertyDefinition({ id: 'custom-property-2' })
            const pendingKey = customPropertySavingKey('acc-1', pending.id)
            const writeResult: Awaited<ReturnType<typeof accountsCustomPropertyValuesCreate>> = {
                id: 'value-1',
                account_id: 'acc-1',
                definition_id: saved.id,
                value: 42,
                created_at: '2026-01-01T00:00:00Z',
                created_by_id: 1,
            }
            let finishPendingWrite!: (value: typeof writeResult) => void
            mockCustomPropertyValuesCreate
                .mockResolvedValueOnce(writeResult)
                .mockImplementationOnce(() => new Promise((resolve) => (finishPendingWrite = resolve)))

            logic.actions.updateAccountCustomProperty('acc-1', saved, null)
            logic.actions.updateAccountCustomProperty('acc-1', pending, null)
            await expectLogic(logic).toDispatchActions(['listLoadDataSuccess'])

            expect(logic.values.isCustomPropertySaving('acc-1', pending.id)).toBe(true)
            expect(logic.values.customPropertyOverrides).toEqual({ [pendingKey]: null })

            finishPendingWrite({ ...writeResult, definition_id: pending.id })
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.customPropertyOverrides).toEqual({})
        })

        it.each([
            ['canonical', buildCustomPropertyDefinition({ is_canonical: true }), 42],
            ['canonical', buildCustomPropertyDefinition({ is_canonical: true }), null],
            ['data warehouse managed', buildCustomPropertyDefinition({ source: createCustomPropertySource() }), 42],
            ['data warehouse managed', buildCustomPropertyDefinition({ source: createCustomPropertySource() }), null],
        ] as const)('does not write a %s property', async (_, definition, value) => {
            logic.actions.updateAccountCustomProperty('acc-1', definition, value)
            await expectLogic(logic).toFinishAllListeners()

            expect(mockCustomPropertyValuesCreate).not.toHaveBeenCalled()
        })

        it('writes a workflow-managed property', async () => {
            const definition = buildCustomPropertyDefinition({ has_workflow_reference: true })
            const capture = jest.spyOn(posthog, 'capture').mockImplementation()
            mockCustomPropertyValuesCreate.mockResolvedValue({
                id: 'value-1',
                account_id: 'acc-1',
                definition_id: definition.id,
                value: 42,
                created_at: '2026-01-01T00:00:00Z',
                created_by_id: 1,
            })

            logic.actions.updateAccountCustomProperty('acc-1', definition, 42)
            await expectLogic(logic).toFinishAllListeners()

            expect(mockCustomPropertyValuesCreate).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), 'acc-1', {
                definition: definition.id,
                value: 42,
            })
            expect(capture).toHaveBeenCalledWith(AccountsEvents.CustomPropertyUpdated, {
                display_type: 'number',
                workflow_reference: true,
            })
        })

        it.each([42, null])('reverts the optimistic override after a failed write of %s', async (value) => {
            const definition = buildCustomPropertyDefinition()
            mockCustomPropertyValuesCreate.mockRejectedValueOnce(new Error('boom'))

            logic.actions.updateAccountCustomProperty('acc-1', definition, value)
            await expectLogic(logic).toFinishAllListeners()

            expect(
                logic.values.customPropertyOverrides[customPropertySavingKey('acc-1', definition.id)]
            ).toBeUndefined()
            expect(logic.values.isCustomPropertySaving('acc-1', definition.id)).toBe(false)
        })
    })

    describe('updateAccountRole', () => {
        it('assigns via the relationships API and masks the cell with an override', async () => {
            const capture = jest.spyOn(posthog, 'capture').mockImplementation()
            const user = buildUser()
            mockRelationshipsCreate.mockResolvedValue(buildRelationship())

            logic.actions.updateAccountRole('acc-1', CSM_ALIAS, user)
            await expectLogic(logic).toFinishAllListeners()

            expect(mockRelationshipsCreate).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), 'acc-1', {
                definition: CSM_DEFINITION_ID,
                user: user.id,
            })
            expect(logic.values.relationshipOverrides[savingRoleKey('acc-1', CSM_ALIAS)]).toEqual([user.id])
            expect(capture).toHaveBeenCalledWith(AccountsEvents.RoleAssigned, expect.objectContaining({ role: 'csm' }))
        })

        it('unassigning ends only the active assignments of that definition', async () => {
            mockRelationshipsList.mockResolvedValue([
                buildRelationship({ id: 'rel-csm', definition: DEFINITIONS[0] }),
                buildRelationship({ id: 'rel-ae', definition: DEFINITIONS[1] }),
            ])
            mockRelationshipsEnd.mockResolvedValue(
                buildRelationship({ id: 'rel-csm', ended_at: '2026-01-02T00:00:00Z' })
            )

            logic.actions.updateAccountRole('acc-1', CSM_ALIAS, null)
            await expectLogic(logic).toFinishAllListeners()

            expect(mockRelationshipsEnd).toHaveBeenCalledTimes(1)
            expect(mockRelationshipsEnd).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), 'acc-1', 'rel-csm')
            expect(logic.values.relationshipOverrides[savingRoleKey('acc-1', CSM_ALIAS)]).toEqual([])
        })

        it('flips savingRoles during the in-flight window', async () => {
            const key = savingRoleKey('acc-1', AE_ALIAS)
            let resolveCreate!: (value: AccountRelationshipApi) => void
            mockRelationshipsCreate.mockReturnValueOnce(
                new Promise<AccountRelationshipApi>((resolve) => {
                    resolveCreate = resolve
                })
            )

            logic.actions.updateAccountRole('acc-1', AE_ALIAS, buildUser())
            await new Promise<void>((r) => setTimeout(r, 0))
            expect(logic.values.savingRoles[key]).toBe(true)
            expect(logic.values.isRoleSaving('acc-1', AE_ALIAS)).toBe(true)

            resolveCreate(buildRelationship())
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.savingRoles[key]).toBeUndefined()
            expect(logic.values.isRoleSaving('acc-1', AE_ALIAS)).toBe(false)
        })

        it('leaves overrides untouched on failure', async () => {
            mockRelationshipsCreate.mockRejectedValueOnce(new Error('boom'))

            logic.actions.updateAccountRole('acc-1', OWNER_ALIAS, buildUser())
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.relationshipOverrides[savingRoleKey('acc-1', OWNER_ALIAS)]).toBeUndefined()
            expect(logic.values.isRoleSaving('acc-1', OWNER_ALIAS)).toBe(false)
        })

        it('is a no-op while a save for the same role is already in flight', async () => {
            let resolveFirst!: (value: AccountRelationshipApi) => void
            mockRelationshipsCreate.mockReturnValueOnce(
                new Promise<AccountRelationshipApi>((resolve) => {
                    resolveFirst = resolve
                })
            )

            logic.actions.updateAccountRole('acc-1', CSM_ALIAS, buildUser({ id: 1, email: 'first@example.com' }))
            await new Promise<void>((r) => setTimeout(r, 0))
            logic.actions.updateAccountRole('acc-1', CSM_ALIAS, buildUser({ id: 2, email: 'second@example.com' }))
            await new Promise<void>((r) => setTimeout(r, 0))

            expect(mockRelationshipsCreate).toHaveBeenCalledTimes(1)

            resolveFirst(buildRelationship())
            await expectLogic(logic).toFinishAllListeners()
        })
    })

    describe('updateAccountTags', () => {
        it('masks the cell optimistically and collapses an editing burst into one PATCH with the final list', async () => {
            mockPartialUpdate.mockResolvedValue(buildAccount({ tags: ['vip', 'churn-risk'] }))

            logic.actions.updateAccountTags('acc-1', ['vip'])
            expect(logic.values.tagOverrides['acc-1']).toEqual(['vip'])
            logic.actions.updateAccountTags('acc-1', ['vip', 'churn-risk'])
            expect(logic.values.tagOverrides['acc-1']).toEqual(['vip', 'churn-risk'])
            await expectLogic(logic).toFinishAllListeners()

            expect(mockPartialUpdate).toHaveBeenCalledTimes(1)
            expect(mockPartialUpdate).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), 'acc-1', {
                tags: ['vip', 'churn-risk'],
            })
        })

        it('reverts the optimistic override and clears saving on failure', async () => {
            mockPartialUpdate.mockRejectedValueOnce(new Error('boom'))

            logic.actions.updateAccountTags('acc-1', ['vip'])
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.tagOverrides['acc-1']).toBeUndefined()
            expect(logic.values.isTagsSaving('acc-1')).toBe(false)
        })
    })

    describe('addTagToFilter', () => {
        it('compounds clicked tags into the filter and ignores tags already filtered', async () => {
            logic.actions.addTagToFilter('vip')
            logic.actions.addTagToFilter('churn-risk')
            logic.actions.addTagToFilter('vip')
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.tagsFilter).toEqual(['vip', 'churn-risk'])
        })
    })

    describe('refresh', () => {
        const emptyTableResponse: AccountsTableQueryResponse = {
            kind: NodeKind.AccountsTableQuery,
            results: [],
            hasMore: false,
            limit: 100,
            offset: 0,
        }

        it('reloads list and metrics once and ignores repeat refreshes while the list node is loading', async () => {
            const pendingResolvers: Array<(response: [number, AccountsTableQueryResponse]) => void> = []
            const queryRequests = jest.fn(
                () =>
                    new Promise<[number, AccountsTableQueryResponse]>((resolve) => {
                        pendingResolvers.push(resolve)
                    })
            )
            useMocks({
                post: {
                    '/api/projects/:team_id/accounts_table_query/': queryRequests,
                },
            })

            const listNode = dataNodeLogic({
                key: ACCOUNTS_TABLE_DATA_NODE_KEY,
                query: logic.values.accountsQuerySource!,
                autoLoad: false,
            })
            const metricsNode = dataNodeLogic({
                key: ACCOUNTS_METRICS_DATA_NODE_KEY,
                query: logic.values.metricsQuery!,
                autoLoad: false,
            })
            listNode.mount()
            metricsNode.mount()

            try {
                const capture = jest.spyOn(posthog, 'capture').mockImplementation()

                logic.actions.refresh()
                expect(listNode.values.responseLoading).toBe(true)
                logic.actions.refresh()

                await new Promise<void>((resolve) => setTimeout(resolve, 0))

                expect(queryRequests).toHaveBeenCalledTimes(2)
                expect(capture.mock.calls.filter(([event]) => event === AccountsEvents.Refreshed)).toHaveLength(1)

                pendingResolvers.splice(0).forEach((resolve) => resolve([200, emptyTableResponse]))
                await expectLogic(listNode).toFinishAllListeners()
                await expectLogic(metricsNode).toFinishAllListeners()
                expect(listNode.values.responseLoading).toBe(false)

                logic.actions.refresh()
                await new Promise<void>((resolve) => setTimeout(resolve, 0))

                expect(queryRequests).toHaveBeenCalledTimes(4)
                expect(capture.mock.calls.filter(([event]) => event === AccountsEvents.Refreshed)).toHaveLength(2)

                pendingResolvers.splice(0).forEach((resolve) => resolve([200, emptyTableResponse]))
                await expectLogic(listNode).toFinishAllListeners()
                await expectLogic(metricsNode).toFinishAllListeners()
            } finally {
                listNode.unmount()
                metricsNode.unmount()
            }
        })

        it('ignores refresh during an in-flight load and allows retry after failure', async () => {
            let rejectInitial!: () => void
            let attempt = 0
            const queryRequests = jest.fn(() => {
                attempt += 1
                if (attempt === 1) {
                    return new Promise<[number, AccountsTableQueryResponse | { detail: string }]>((resolve) => {
                        rejectInitial = () => resolve([500, { detail: 'server error' }])
                    })
                }
                return [200, emptyTableResponse] as [number, AccountsTableQueryResponse]
            })
            useMocks({
                post: {
                    '/api/projects/:team_id/accounts_table_query/': queryRequests,
                },
            })

            const listNode = dataNodeLogic({
                key: ACCOUNTS_TABLE_DATA_NODE_KEY,
                query: logic.values.accountsQuerySource!,
                autoLoad: false,
            })
            const metricsNode = dataNodeLogic({
                key: ACCOUNTS_METRICS_DATA_NODE_KEY,
                query: logic.values.metricsQuery!,
                autoLoad: false,
            })
            listNode.mount()
            metricsNode.mount()
            silenceKeaLoadersErrors()

            try {
                const capture = jest.spyOn(posthog, 'capture').mockImplementation()

                listNode.actions.loadData('force_async')
                expect(listNode.values.responseLoading).toBe(true)

                logic.actions.refresh()
                await new Promise<void>((resolve) => setTimeout(resolve, 0))

                expect(queryRequests).toHaveBeenCalledTimes(1)
                expect(capture.mock.calls.filter(([event]) => event === AccountsEvents.Refreshed)).toHaveLength(0)

                rejectInitial()
                await expectLogic(listNode).toFinishAllListeners()
                expect(listNode.values.responseLoading).toBe(false)

                logic.actions.refresh()
                await expectLogic(listNode).toFinishAllListeners()
                await expectLogic(metricsNode).toFinishAllListeners()

                expect(queryRequests).toHaveBeenCalledTimes(3)
                expect(capture.mock.calls.filter(([event]) => event === AccountsEvents.Refreshed)).toHaveLength(1)
            } finally {
                listNode.unmount()
                metricsNode.unmount()
            }
        })
    })
})
