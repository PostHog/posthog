import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { recentItemsModel } from '~/models/recentItemsModel'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

import { searchListsLogic } from './searchListsLogic'
import { searchLogic } from './searchLogic'
import { SEARCH_TAB_CATEGORY, filterSearchItems } from './utils'

/** Poll until a condition holds. The searches settle in no fixed order, so an ordered
 *  `toDispatchActions` list would wait on an action that had already gone past. */
const waitFor = async (condition: () => boolean, timeoutMs = 4000): Promise<void> => {
    const deadline = Date.now() + timeoutMs
    while (!condition()) {
        if (Date.now() > deadline) {
            throw new Error('Timed out waiting for the other searches to settle')
        }
        await new Promise((resolve) => setTimeout(resolve, 25))
    }
}

describe('searchLogic', () => {
    let logic: ReturnType<typeof searchLogic.build>
    let personSearchCalls: { clientQueryId?: string; signal?: AbortSignal }[]
    let cancelledQueryIds: string[]
    let personListMock: jest.SpyInstance

    const neverResolvingPersonSearch = (): void => {
        personListMock.mockImplementation((params, options) => {
            personSearchCalls.push({ clientQueryId: params?.client_query_id, signal: options?.signal })
            return new Promise((_resolve, reject) => {
                options?.signal?.addEventListener('abort', () => {
                    reject(Object.assign(new Error('The user aborted a request.'), { name: 'AbortError' }))
                })
            })
        })
    }

    const searchOnceProductsLoad = async (search: string): Promise<void> => {
        await expectLogic(recentItemsModel).toDispatchActions(['loadSceneLogViewsSuccess'])
        logic.actions.setSearch(search)
    }

    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/search/': { results: [], counts: {} },
                '/api/projects/:team_id/file_system/': { results: [], count: 0 },
                '/api/projects/:team_id/file_system/log_view/': [],
                '/api/projects/:team_id/conversations/tickets/': { results: [], count: 0 },
            },
        })
        initKeaTests()

        personSearchCalls = []
        cancelledQueryIds = []
        personListMock = jest.spyOn(api.persons, 'list')
        jest.spyOn(api, 'cancelQuery').mockImplementation(async (clientQueryId: string) => {
            cancelledQueryIds.push(clientQueryId)
        })

        logic = searchLogic({ logicKey: 'test' })
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        jest.restoreAllMocks()
    })

    it('aborts and cancels the in-flight person search when the term is cleared', async () => {
        neverResolvingPersonSearch()

        await expectLogic(logic, () => logic.actions.setSearch('alice')).toDispatchActions(['loadPersonSearchResults'])
        expect(personSearchCalls).toHaveLength(1)
        const { clientQueryId, signal } = personSearchCalls[0]
        expect(clientQueryId).toBeTruthy()
        expect(signal?.aborted).toBe(false)

        await expectLogic(logic, () => logic.actions.setSearch('')).toDispatchActions([
            'loadPersonSearchResultsFailure',
        ])
        expect(signal?.aborted).toBe(true)
        expect(cancelledQueryIds).toEqual([clientQueryId])
        expect(logic.values.personSearchResultsLoading).toBe(false)
    })

    it('cancels the previous person search on a new term without clearing the loading state', async () => {
        neverResolvingPersonSearch()

        await expectLogic(logic, () => logic.actions.setSearch('alice')).toDispatchActions(['loadPersonSearchResults'])
        await expectLogic(logic, () => logic.actions.setSearch('alice b')).toDispatchActions([
            'loadPersonSearchResults',
        ])

        expect(personSearchCalls).toHaveLength(2)
        expect(personSearchCalls[0].signal?.aborted).toBe(true)
        expect(personSearchCalls[1].signal?.aborted).toBe(false)
        expect(cancelledQueryIds).toEqual([personSearchCalls[0].clientQueryId])

        // The superseded run must not settle the loader the newer run now owns.
        await expectLogic(logic).toNotHaveDispatchedActions(['loadPersonSearchResultsFailure'])
        expect(logic.values.personSearchResultsLoading).toBe(true)
    })

    it.each([
        ['materialized views', 'productsItems', 'Data catalog Tables & views'],
        ['data modeling', 'productsItems', 'Data catalog Tables & views'],
        ['batch exports', 'productsItems', 'Destinations Batch exports'],
        ['insights', 'productsItems', 'Product analytics'],
        ['semantic layer', 'productsItems', 'Data catalog'],
        ['Semantic Layer', 'productsItems', 'Data catalog'],
        ['semanticlayer', 'productsItems', 'Data catalog'],
        ['semantic-layer', 'productsItems', 'Data catalog'],
        ['featureflags', 'productsItems', 'Feature flags'],
        ['Feature Flags', 'productsItems', 'Feature flags'],
    ] as const)('finds an item by a manifest search keyword: %s', (search, selector, itemName) => {
        const matches = filterSearchItems(logic.values[selector], search)
        expect(matches.map((item) => item.name)).toContain(itemName)
    })

    it.each([
        ['data quality', true],
        ['dataquality', true],
        ['Data-Quality', true],
        ['', false],
    ])('lists the Data catalog data quality section for search %j: %s', async (search, listed) => {
        await searchOnceProductsLoad(search)

        const rows = logic.values.allCategories.flatMap((category) =>
            category.items.filter((item) => item.href === urls.dataCatalog('data-quality'))
        )
        expect(rows.map((row) => ({ displayName: row.displayName, parentName: row.parentName }))).toEqual(
            listed ? [{ displayName: 'Data quality', parentName: 'Data catalog' }] : []
        )
    })

    it.each([
        ['batch exports', [], '/data-management/destinations?tab=batch'],
        ['metrics viewer', [], '/metrics?activeTab=viewer'],
        ['dashboards cross-project', [FEATURE_FLAGS.CROSS_PROJECT_DASHBOARDS], '/dashboard?tab=cross-project'],
        ['tracing sql', [FEATURE_FLAGS.TRACING_SCENE_TABS], '/tracing?tab=sql'],
        ['reusable widgets', [], '/notebooks?tab=widgets'],
        ['replay vision usage', [], '/replay-vision?tab=usage'],
    ])('links the tab row found by %j with flags %j to %s', async (search, flags, href) => {
        featureFlagLogic.actions.setFeatureFlags([], Object.fromEntries(flags.map((flag) => [flag, true])))
        await searchOnceProductsLoad(search)

        const tabs = logic.values.allCategories.find((category) => category.key === SEARCH_TAB_CATEGORY)
        expect(tabs?.items.map((item) => item.href)).toContain(href)
    })

    it.each([
        [AccessControlLevel.None, "You don't have access to Playground"],
        [AccessControlLevel.Viewer, undefined],
    ])('gates the Prompts Playground tab row by playground access %s', async (access, disabledReason) => {
        const priorAppContext = window.POSTHOG_APP_CONTEXT
        try {
            window.POSTHOG_APP_CONTEXT = {
                ...priorAppContext,
                effective_resource_access_control: {
                    ...priorAppContext?.effective_resource_access_control,
                    [AccessControlResourceType.LlmPlayground]: access,
                },
            } as AppContext
            await searchOnceProductsLoad('playground')

            const tabs = logic.values.allCategories.find((category) => category.key === SEARCH_TAB_CATEGORY)
            const row = tabs?.items.find((item) => item.href === urls.aiObservabilityPlayground())
            expect(row).toMatchObject({ parentName: 'Prompts', disabledReason })
        } finally {
            window.POSTHOG_APP_CONTEXT = priorAppContext
        }
    })

    it('does not list every tab row for "ab", which only resembles the group name', async () => {
        await searchOnceProductsLoad('ab')

        const rows = logic.values.allCategories.flatMap((category) => category.items)
        expect(rows.some((item) => item.category === SEARCH_TAB_CATEGORY)).toBe(true)
        expect(rows.map((item) => item.href)).not.toContain('/metrics?activeTab=viewer')
    })

    it.each([
        ['errors', 'tools', 'Error tracking'],
        ['support', 'tools', 'Support'],
        ['my tickets', 'tools', 'Your tickets'],
        ['log out', 'actions', 'Log out'],
    ])('for "%s" lists first in %s: %s', async (search, key, name) => {
        await searchOnceProductsLoad(search)

        const category = logic.values.allCategories.find((category) => category.key === key)
        expect(category?.items[0]?.name).toBe(name)
    })

    it('lists the Tabs group above Settings', async () => {
        searchListsLogic({ commandPalette: false }).actions.setSettingsSections([
            {
                id: 'environment-web-analytics',
                level: 'environment',
                titleString: 'Web vitals',
                settings: [
                    {
                        id: 'web-vitals-autocapture',
                        hasTitle: true,
                        titleString: 'Web vitals',
                        descriptionString: null,
                    },
                ],
            },
        ])
        await searchOnceProductsLoad('web vitals')

        const keys = logic.values.allCategories.map((category) => category.key)
        expect(keys).toContain('settings')
        expect(keys.indexOf(SEARCH_TAB_CATEGORY)).toBeGreaterThan(-1)
        expect(keys.indexOf(SEARCH_TAB_CATEGORY)).toBeLessThan(keys.indexOf('settings'))
    })

    it.each([
        ['newflag', 'New Feature flag'],
        ['new flag', 'New Feature flag'],
        ['New Feature Flag', 'New Feature flag'],
        ['newfeatureflag', 'New Feature flag'],
        ['create flag', 'New Feature flag'],
        ['new site app', 'New Web script'],
        ['new site_app', 'New Web script'],
    ])('puts the right item first in the create category for %j', (search, expectedFirst) => {
        logic.actions.setSearch(search)

        const create = logic.values.allCategories.find((category) => category.key === 'create')
        expect(create?.items[0]?.name).toBe(expectedFirst)
    })

    it('maps matching support tickets into their own category', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/conversations/tickets/': {
                    count: 1,
                    results: [
                        {
                            id: '01890a1b-2c3d-4e5f-8a9b-0c1d2e3f4a5b',
                            ticket_number: 4321,
                            status: 'on_hold',
                            email_subject: 'Invoice looks wrong',
                            last_message_text: 'We were charged twice',
                        },
                    ],
                },
            },
        })

        await expectLogic(logic, () => logic.actions.setSearch('invoice')).toDispatchActions([
            'loadTicketSearchResultsSuccess',
        ])

        expect(logic.values.ticketItems).toEqual([
            expect.objectContaining({
                name: '#4321 Invoice looks wrong',
                category: 'tickets',
                href: urls.supportTicketDetail(4321),
                productCategory: 'On hold',
            }),
        ])
        expect(logic.values.allCategories.find((category) => category.key === 'tickets')?.items).toHaveLength(1)
    })

    it('maps views and endpoints into separate categories and detail scenes', async () => {
        useMocks({
            get: {
                '/api/environments/:team_id/search/': {
                    results: [
                        {
                            result_id: 'view-id',
                            type: 'data_warehouse_view',
                            rank: 1,
                            extra_fields: { name: 'orders_by_day', node_id: 'node-id' },
                        },
                        {
                            result_id: 'endpoint-id',
                            type: 'endpoint',
                            rank: 1,
                            extra_fields: { name: 'orders_api' },
                        },
                    ],
                    counts: {},
                },
            },
        })

        await expectLogic(logic, () => logic.actions.setSearch('orders')).toDispatchActions([
            'loadUnifiedSearchResultsSuccess',
        ])

        expect(logic.values.allCategories.find((category) => category.key === 'data_warehouse_view')?.items).toEqual([
            expect.objectContaining({
                name: 'orders_by_day',
                category: 'data_warehouse_view',
                href: urls.nodeDetail('node-id'),
                itemType: 'data_modeling',
            }),
        ])
        expect(logic.values.allCategories.find((category) => category.key === 'endpoint')?.items).toEqual([
            expect.objectContaining({
                name: 'orders_api',
                category: 'endpoint',
                href: urls.endpoint('orders_api'),
                itemType: 'endpoints',
            }),
        ])
    })

    it.each([
        ['shows canvases when the Today navigation flag is on', true, [urls.canvasDetail('canvas-id')]],
        ['hides canvases when the Today navigation flag is off', false, undefined],
    ])('%s', async (_name, flagOn, expectedHrefs) => {
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.TODAY_RAIL_NAV]: flagOn })
        useMocks({
            get: {
                '/api/environments/:team_id/search/': ({ request }) => {
                    const entities = new URL(request.url).searchParams.getAll('entities')
                    const canvasRequested = entities.length === 0 || entities.includes('canvas')
                    return [
                        200,
                        {
                            results: canvasRequested
                                ? [
                                      {
                                          result_id: 'canvas-id',
                                          type: 'canvas',
                                          rank: 1,
                                          extra_fields: { name: 'Revenue board' },
                                      },
                                  ]
                                : [],
                            counts: {},
                        },
                    ]
                },
            },
        })

        await expectLogic(logic, () => logic.actions.setSearch('revenue')).toDispatchActions([
            'loadUnifiedSearchResultsSuccess',
        ])

        const canvasCategory = logic.values.allCategories.find((category) => category.key === 'canvas')
        expect(canvasCategory?.items.map((item) => item.href)).toEqual(expectedHrefs)
    })

    // A Slack or widget ticket has no email subject, so the first message stands in as the title.
    it('falls back to the last message when a ticket has no subject', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/conversations/tickets/': {
                    count: 1,
                    results: [
                        {
                            id: '01890a1b-2c3d-4e5f-8a9b-0c1d2e3f4a5c',
                            ticket_number: 77,
                            status: 'open',
                            email_subject: null,
                            last_message_text: 'Session replay is not recording',
                        },
                    ],
                },
            },
        })

        await expectLogic(logic, () => logic.actions.setSearch('replay')).toDispatchActions([
            'loadTicketSearchResultsSuccess',
        ])

        expect(logic.values.ticketItems[0].name).toBe('#77 Session replay is not recording')
    })

    // Free-text ticket search scans message content, so the palette must not send one per
    // keystroke while a query is still a letter or two long.
    it('does not search tickets until the query is long enough', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/conversations/tickets/': {
                    count: 1,
                    results: [{ id: 'ticket-uuid', ticket_number: 12, status: 'open', email_subject: 'Billing' }],
                },
            },
        })

        await expectLogic(logic, () => logic.actions.setSearch('bi')).toDispatchActions([
            'loadTicketSearchResultsSuccess',
        ])
        expect(logic.values.ticketItems).toEqual([])

        await expectLogic(logic, () => logic.actions.setSearch('bill')).toDispatchActions([
            'loadTicketSearchResultsSuccess',
        ])
        expect(logic.values.ticketItems).toHaveLength(1)
    })

    // Ticket search scans message content, so it is the slowest query in the palette and the one
    // most likely to still be in flight when the others settle. Leaving it out of `isSearching`
    // let the status line read "No results found" over a search that had not finished.
    it('still counts as searching while only tickets are in flight', async () => {
        personListMock.mockResolvedValue({ results: [] })
        // The mock team has group types, so the groups query would otherwise stay in flight and
        // hold `isSearching` true on its own, hiding the very thing under test.
        jest.spyOn(api.groups, 'listClickhouse').mockResolvedValue({ results: [], columns: [] } as any)
        useMocks({
            get: {
                '/api/projects/:team_id/conversations/tickets/': () => new Promise(() => {}),
            },
        })

        logic.actions.setSearch('billing')

        // Every other search has to have settled, or `isSearching` would be true for a reason
        // other than the one under test. They finish in no fixed order, so wait on the values.
        await waitFor(
            () =>
                !logic.values.searchPending &&
                !logic.values.searchedRecentsLoading &&
                !logic.values.unifiedSearchResultsLoading &&
                !logic.values.groupSearchResultsLoading &&
                !logic.values.personSearchResultsLoading &&
                !logic.values.playlistSearchResultsLoading
        )

        expect(logic.values.ticketSearchResultsLoading).toBe(true)
        expect(logic.values.isSearching).toBe(true)
    })

    it('does not cancel a person search that already returned', async () => {
        personListMock.mockResolvedValue({ results: [] })

        await expectLogic(logic, () => logic.actions.setSearch('alice')).toDispatchActions([
            'loadPersonSearchResultsSuccess',
        ])
        await expectLogic(logic, () => logic.actions.setSearch('')).toFinishAllListeners()

        expect(cancelledQueryIds).toEqual([])
    })

    it.each([
        ['a bare number', '4821', { 'experiment-4821': '#4821' }],
        ['a number with a leading #', '#4821', { 'experiment-4821': '#4821' }],
        ['a number with leading zeros', '04821', { 'experiment-4821': '#4821' }],
        ['text', 'checkout', {}],
    ])('labels only the row found by its ID, for %s', async (_label, search, expectedLabels) => {
        personListMock.mockResolvedValue({ results: [] })
        useMocks({
            get: {
                '/api/environments/:team_id/search/': {
                    results: [
                        { type: 'experiment', result_id: '4821', rank: 1, extra_fields: { name: 'Checkout redesign' } },
                        { type: 'experiment', result_id: '17', rank: 0.6, extra_fields: { name: 'Checkout 4821' } },
                        { type: 'action', result_id: '4821', rank: 0.5, extra_fields: { name: 'Checkout 4821' } },
                    ],
                },
            },
        })

        await expectLogic(logic, () => logic.actions.setSearch(search)).toDispatchActions([
            'loadUnifiedSearchResultsSuccess',
        ])

        const labels = Object.fromEntries(
            Object.values(logic.values.unifiedSearchItems)
                .flat()
                .filter((item) => item.leadingLabel)
                .map((item) => [item.id, item.leadingLabel])
        )
        expect(labels).toEqual(expectedLabels)
    })
})
