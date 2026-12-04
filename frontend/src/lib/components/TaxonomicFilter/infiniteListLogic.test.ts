import { MOCK_DEFAULT_TEAM, MOCK_TEAM_ID } from 'lib/api.mock'

import { getContext } from 'kea'
import { expectLogic, partial } from 'kea-test-utils'
import posthog from 'posthog-js'

import {
    hasRecentContext,
    recentTaxonomicFiltersLogic,
} from 'lib/components/TaxonomicFilter/recentTaxonomicFiltersLogic'
import { TaxonomicFilterGroupType, isHiddenEventStandIn } from 'lib/components/TaxonomicFilter/types'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { databaseTableListLogic } from 'scenes/data-management/database/databaseTableListLogic'
import { dataWarehouseSettingsSceneLogic } from 'scenes/data-warehouse/settings/dataWarehouseSettingsSceneLogic'
import { teamLogic } from 'scenes/teamLogic'

import { FlagEvaluationsModeEnumApi } from '~/generated/core/api.schemas'
import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { Mocks } from '~/mocks/utils'
import { dashboardsModel } from '~/models/dashboardsModel'
import { initKeaTests } from '~/test/init'
import { mockEventDefinitions, mockEventPropertyDefinitions } from '~/test/mocks'
import { AppContext, PropertyDefinition, PropertyFilterType, PropertyOperator, PropertyType } from '~/types'

import { joinsLogic } from 'products/data_warehouse/frontend/shared/logics/joinsLogic'

import { clearApiCache, infiniteListLogic } from './infiniteListLogic'
import { taxonomicFilterLogic } from './taxonomicFilterLogic'
import { hasPinnedContext, taxonomicFilterPinnedPropertiesLogic } from './taxonomicFilterPinnedPropertiesLogic'

window.POSTHOG_APP_CONTEXT = {
    current_team: { id: MOCK_TEAM_ID },
    current_project: { id: MOCK_TEAM_ID },
} as unknown as AppContext

// The disposables plugin pauses and resumes on `visibilitychange`, reading `document.hidden`, so a
// test that backgrounds the tab has to move the property before dispatching the event.
const setTabHidden = (hidden: boolean): void => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
    document.dispatchEvent(new Event('visibilitychange'))
}

function setFlagEvaluationsMode(mode: FlagEvaluationsModeEnumApi): void {
    teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, flag_evaluations_mode: mode })
}

describe('infiniteListLogic', () => {
    let logic: ReturnType<typeof infiniteListLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team/event_definitions': ({ request }) => {
                    const url = new URL(request.url)
                    const search = url.searchParams.get('search')
                    const limit = Number(url.searchParams.get('limit'))
                    const offset = Number(url.searchParams.get('offset'))
                    const results = search
                        ? mockEventDefinitions.filter((e) => e.name.includes(search))
                        : mockEventDefinitions
                    const paginatedResults = results.filter((_, index) => index >= offset && index < offset + limit)

                    return [
                        200,
                        {
                            results: paginatedResults,
                            count: results.length,
                        },
                    ]
                },
                '/api/projects/:team/property_definitions': ({ request }) => {
                    const url = new URL(request.url)
                    const search = url.searchParams.get('search')
                    let results = search
                        ? mockEventPropertyDefinitions.filter((e) => e.name.includes(search))
                        : mockEventPropertyDefinitions
                    if (url.searchParams.has('filter_by_event_names')) {
                        const isEventProperty = url.searchParams.get('filter_by_event_names') === 'true'
                        results = results.filter(
                            (e: PropertyDefinition) => e.is_seen_on_filtered_events === isEventProperty
                        )
                    }
                    return [
                        200,
                        {
                            results,
                            count: results.length,
                        },
                    ]
                },
            },
        })
        initKeaTests()
        clearApiCache()
    })

    const logicWith = (props: Record<string, any>): ReturnType<typeof infiniteListLogic.build> => {
        const defaultProps = {
            taxonomicFilterLogicKey: 'testList',
            listGroupType: TaxonomicFilterGroupType.Events,
            taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
            showNumericalPropsOnly: false,
        }
        const logicWithProps = infiniteListLogic({ ...defaultProps, ...props })
        logicWithProps.mount()
        return logicWithProps
    }

    it.each([
        [TaxonomicFilterGroupType.EmailAddresses, 'sample', true, false],
        [TaxonomicFilterGroupType.EmailAddresses, 'sample@', true, true],
        [TaxonomicFilterGroupType.EmailAddresses, 'example.com', true, true],
        [TaxonomicFilterGroupType.EmailAddresses, 'a@', true, false],
        [TaxonomicFilterGroupType.PageviewUrls, 'overview', true, false],
        [TaxonomicFilterGroupType.PageviewUrls, '/overview', true, true],
        [TaxonomicFilterGroupType.PageviewUrls, 'example.com', true, true],
        [TaxonomicFilterGroupType.PageviewEvents, 'overview', true, false],
        [TaxonomicFilterGroupType.PageviewEvents, 'https://example.com', true, true],
        [TaxonomicFilterGroupType.EmailAddresses, 'sample', false, true],
        [TaxonomicFilterGroupType.PageviewUrls, 'overview', false, true],
        [TaxonomicFilterGroupType.PageviewEvents, 'overview', false, true],
    ])('gates %s search %s with flag=%s and fetch=%s', async (groupType, query, enabled, shouldFetch) => {
        const searches: string[] = []
        const valuesResponse = ({
            request,
        }: {
            request: Request
        }): [number, { results: { name: string }[]; count: number }] => {
            const value = new URL(request.url).searchParams.get('value') ?? ''
            searches.push(value)
            return [200, { results: [{ name: value }], count: 1 }]
        }
        useMocks({
            get: {
                '/api/projects/:team/persons/values/': valuesResponse,
                '/api/projects/:team/events/values/': valuesResponse,
            },
        })
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.TAXONOMIC_FILTER_VALUE_SEARCH_GATING]: enabled })
        const list = logicWith({ listGroupType: groupType, taxonomicGroupTypes: [groupType] })
        await expectLogic(list, () => list.actions.setSearchQuery(query)).toDispatchActions(['loadRemoteItemsSuccess'])
        expect(searches).toEqual(shouldFetch ? [query] : [])
        expect(list.values.remoteItems.results).toEqual(shouldFetch ? [{ name: query }] : [])
        if (!shouldFetch) {
            expect(posthog.capture).not.toHaveBeenCalledWith('taxonomic filter empty result', expect.anything())
        }
    })

    it('cancels a pending value search when the next query is gated', async () => {
        useMocks({
            get: {
                '/api/projects/:team/persons/values/': () => new Promise(() => {}),
            },
        })
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.TAXONOMIC_FILTER_VALUE_SEARCH_GATING]: true })
        jest.useFakeTimers()
        let list: ReturnType<typeof infiniteListLogic.build> | undefined
        try {
            list = logicWith({
                listGroupType: TaxonomicFilterGroupType.EmailAddresses,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.EmailAddresses],
            })
            list.actions.setSearchQuery('sample@')
            await jest.advanceTimersByTimeAsync(600)
            const previousController = list.cache.abortController
            expect(previousController).not.toBeNull()
            expect(previousController?.signal.aborted).toBe(false)

            list.actions.setSearchQuery('sample')
            await jest.advanceTimersByTimeAsync(600)
            expect(previousController?.signal.aborted).toBe(true)
            expect(list.cache.abortController).toBeNull()
            expect(list.values.remoteItems).toMatchObject({ searchQuery: 'sample', results: [] })

            await jest.advanceTimersByTimeAsync(31000)
            expect(list.values.showErrorState).toBe(false)
            expect(list.values.remoteItems).toMatchObject({ searchQuery: 'sample', results: [] })
        } finally {
            list?.unmount()
            featureFlagLogic.actions.setFeatureFlags([], {
                [FEATURE_FLAGS.TAXONOMIC_FILTER_VALUE_SEARCH_GATING]: false,
            })
            featureFlagLogic.unmount()
            jest.useRealTimers()
        }
    })

    it('shows loading while the dashboard list loads', async () => {
        let completeDashboardLoad!: () => void
        const dashboardLoad = new Promise<void>((resolve) => {
            completeDashboardLoad = resolve
        })
        useMocks({
            get: {
                '/api/environments/:team/dashboards/': async () => {
                    await dashboardLoad
                    return [200, { count: 0, next: null, previous: null, results: [] }]
                },
            },
        })

        dashboardsModel.mount()
        const dashboardsList = logicWith({
            listGroupType: TaxonomicFilterGroupType.Dashboards,
            taxonomicGroupTypes: [TaxonomicFilterGroupType.Dashboards],
        })

        expect(dashboardsList.values.showLoadingState).toBe(true)
        expect(dashboardsList.values.showEmptyState).toBe(false)

        completeDashboardLoad()
        await expectLogic(dashboardsModel).toDispatchActions(['loadDashboardsSuccess'])
    })

    it.each([
        { state: 'initial request pending', initialCompleted: false, previousSearchPending: false, clear: false },
        { state: 'initial request completed', initialCompleted: true, previousSearchPending: false, clear: false },
        { state: 'previous search pending', initialCompleted: true, previousSearchPending: true, clear: false },
        { state: 'clearing during initial load', initialCompleted: false, previousSearchPending: false, clear: true },
    ])('debounces each query change with $state', async ({ initialCompleted, previousSearchPending, clear }) => {
        const searches: string[] = []
        let completeInitial!: () => void
        const initialResponse = new Promise<void>((resolve) => {
            completeInitial = resolve
        })
        let completePreviousSearch!: () => void
        const previousSearchResponse = new Promise<void>((resolve) => {
            completePreviousSearch = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team/event_definitions': async ({ request }) => {
                    const search = new URL(request.url).searchParams.get('search') ?? ''
                    searches.push(search)
                    if (!search) {
                        await initialResponse
                    }
                    if (search === 'prior') {
                        await previousSearchResponse
                    }
                    return [200, { results: [{ name: search || 'initial_event' }], count: 1 }]
                },
            },
        })
        jest.useFakeTimers()
        const searchLogic = logicWith({})
        try {
            await jest.advanceTimersByTimeAsync(1)
            expect(searches).toEqual([''])
            if (initialCompleted) {
                completeInitial()
                await jest.advanceTimersByTimeAsync(0)
                expect(searchLogic.values.remoteItems.first).toBeFalsy()
            }
            if (previousSearchPending) {
                searchLogic.actions.setSearchQuery('prior')
                await jest.advanceTimersByTimeAsync(500)
                expect(searches).toEqual(['', 'prior'])
            }
            const beforeTyping = [...searches]
            const queries = clear ? ['e', 'em', 'e', ''] : ['e', 'em', 'ema', 'emai', 'email']
            const finalQuery = queries[queries.length - 1]
            for (const query of queries) {
                searchLogic.actions.setSearchQuery(query)
                await jest.advanceTimersByTimeAsync(100)
            }
            expect(searchLogic.values.searchQuery).toBe(finalQuery)
            expect(searches).toEqual(beforeTyping)
            await jest.advanceTimersByTimeAsync(399)
            expect(searches).toEqual(beforeTyping)
            await jest.advanceTimersByTimeAsync(1)
            expect(searches).toEqual([...beforeTyping, finalQuery])
            completeInitial()
            completePreviousSearch()
            await jest.advanceTimersByTimeAsync(0)
            expect(searchLogic.values.remoteItems.searchQuery).toBe(finalQuery)
        } finally {
            completeInitial()
            completePreviousSearch()
            jest.useRealTimers()
        }
    })

    describe('index', () => {
        it('defaults to 0 when whether the first item should be selected is not specified', async () => {
            await expectLogic(logicWith({})).toMatchValues({
                index: 0,
            })
        })

        it('is 0 when the first item should be selected', async () => {
            await expectLogic(logicWith({ selectFirstItem: true })).toMatchValues({
                index: 0,
            })
        })

        it('is -1 when first item should not be selected', async () => {
            await expectLogic(logicWith({ selectFirstItem: false })).toMatchValues({
                index: -1,
            })
        })
    })

    describe('events with remote data source', () => {
        beforeEach(() => {
            logic = infiniteListLogic({
                taxonomicFilterLogicKey: 'testList',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
            })
            logic.mount()
        })

        it('calls loadRemoteItems on mount', async () => {
            await expectLogic(logic)
                .toDispatchActions(['loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    remoteItems: partial({
                        results: partial([partial({ name: 'event1' })]),
                    }),
                })
        })

        it('stamps the remote load duration so callers can report search latency', async () => {
            await expectLogic(logic)
                .toDispatchActions(['loadRemoteItemsSuccess'])
                .toMatchValues({
                    remoteItems: partial({ loadDurationMs: expect.any(Number) }),
                })
        })

        it('can set the index', async () => {
            await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess']) // wait for data
            expectLogic(logic).toMatchValues({ index: 0, remoteItems: partial({ count: 156 }) })
            expectLogic(logic, () => logic.actions.setIndex(1)).toMatchValues({
                remoteItems: partial({ count: 156 }),
                index: 1,
            })
        })

        it('toggles pinned rows and keeps the highlighted index in sync', async () => {
            await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess']) // wait for data

            await expectLogic(logic, () => logic.actions.togglePinnedRow(1)).toMatchValues({
                index: 1,
                pinnedRowIndex: 1,
            })

            await expectLogic(logic, () => logic.actions.togglePinnedRow(1)).toMatchValues({
                index: 1,
                pinnedRowIndex: null,
            })
        })

        it('setting search query filters events', async () => {
            await expectLogic(logic, () => {
                logic.actions.setSearchQuery('event')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    searchQuery: 'event',
                    remoteItems: partial({
                        count: 3,
                        results: partial([partial({ name: 'event1' })]),
                    }),
                })
        })

        describe('"All events" visibility', () => {
            it('shows "All events" when the search query is empty', async () => {
                await expectLogic(logic)
                    .toDispatchActions(['loadRemoteItemsSuccess'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        localItems: partial({
                            count: 1,
                            results: [{ name: 'All events', value: null }],
                        }),
                    })
            })

            it.each([
                ['All e', 'prefix'],
                ['all events', 'lowercase'],
                ['ALL EVENTS', 'uppercase'],
                ['All Events', 'title case'],
                ['events', 'suffix only'],
                ['ll ev', 'mid substring'],
            ])('shows "All events" when the search query is %s (%s)', async (query) => {
                await expectLogic(logic, () => {
                    logic.actions.setSearchQuery(query)
                })
                    .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        localItems: partial({
                            count: 1,
                            results: [{ name: 'All events', value: null }],
                        }),
                    })
            })

            it.each([
                ['mcp tool call', 'long unrelated query'],
                ['foobar', 'short unrelated query'],
                ['xyz', 'no overlap'],
                ['$pageview', 'real event name'],
            ])('hides "All events" when the search query is %s (%s)', async (query) => {
                await expectLogic(logic, () => {
                    logic.actions.setSearchQuery(query)
                })
                    .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        localItems: partial({
                            count: 0,
                            results: [],
                        }),
                    })
            })

            it('excludes "All events" from the combined items list for a non-matching query but keeps remote events', async () => {
                await expectLogic(logic, () => {
                    logic.actions.setSearchQuery('event')
                })
                    .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        // Remote /event_definitions mock returns 3 events whose names contain "event".
                        // "All events" also contains "event" so the meta option is kept as the first local item.
                        items: partial({
                            count: 4,
                            results: partial([{ name: 'All events', value: null }, partial({ name: 'event1' })]),
                        }),
                    })

                await expectLogic(logic, () => {
                    logic.actions.setSearchQuery('mcp tool call')
                })
                    .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        // Remote mock returns 0 matches; local "All events" is filtered out by substring match.
                        items: partial({
                            count: 0,
                            results: [],
                        }),
                    })
            })

            it('restores "All events" when the search query is cleared', async () => {
                await expectLogic(logic, () => {
                    logic.actions.setSearchQuery('mcp tool call')
                })
                    .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        localItems: partial({ count: 0 }),
                    })

                await expectLogic(logic, () => {
                    logic.actions.setSearchQuery('')
                })
                    .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        localItems: partial({
                            count: 1,
                            results: [{ name: 'All events', value: null }],
                        }),
                    })
            })
        })

        it('resets pinned state when the search query changes', async () => {
            await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess']) // wait for data
            await expectLogic(logic, () => logic.actions.togglePinnedRow(1)).toMatchValues({
                pinnedRowIndex: 1,
            })

            await expectLogic(logic, () => {
                logic.actions.setSearchQuery('event')
            })
                .toFinishAllListeners()
                .toMatchValues({
                    searchQuery: 'event',
                    pinnedRowIndex: null,
                    hasAppliedInitialPin: false,
                })
        })

        it('setting search query loads remote items', async () => {
            await expectLogic(logic, () => {
                logic.actions.setSearchQuery('event')
            })
                .toDispatchActions([
                    'setSearchQuery',
                    'loadRemoteItems',
                    'loadRemoteItemsSuccess',
                    'infiniteListResultsReceived',
                ])
                .toFinishAllListeners()
                .toMatchValues({
                    searchQuery: 'event',
                    remoteItems: partial({
                        count: 3,
                        results: partial([partial({ name: 'event1' })]),
                    }),
                    remoteItemsLoading: false,
                })
        })

        it('selects the selected item', async () => {
            await expectLogic(logic)
                .toDispatchActions(['loadRemoteItemsSuccess'])
                .toMatchValues({ selectedItem: partial({ name: 'All events', value: null }) })

            await expectLogic(logic, () => {
                logic.actions.moveDown()
                logic.actions.selectSelected()
            }).toDispatchActions([
                logic.actionCreators.selectSelected(),
                ({ type, payload }) =>
                    type === logic.actionTypes.selectItem &&
                    payload.group.type === TaxonomicFilterGroupType.Events &&
                    payload.value === 'event1' &&
                    payload.item.name === 'event1',
            ])
        })
        describe('events with local and remote data sources', () => {
            it('can set the index up and down as a circular list', async () => {
                await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess']) // wait for data
                expectLogic(logic).toMatchValues({
                    index: 0,
                    remoteItems: partial({ count: 156 }),
                    localItems: partial({ count: 1 }),
                    items: partial({ count: 157 }),
                })
                expectLogic(logic, () => logic.actions.moveUp()).toMatchValues({ index: 156 })
                expectLogic(logic, () => logic.actions.moveUp()).toMatchValues({ index: 155 })
                expectLogic(logic, () => logic.actions.moveDown()).toMatchValues({ index: 156 })
                expectLogic(logic, () => logic.actions.moveDown()).toMatchValues({ index: 0 })
                expectLogic(logic, () => logic.actions.moveDown()).toMatchValues({ index: 1 })
                expectLogic(logic, () => logic.actions.moveUp()).toMatchValues({ index: 0 })
            })

            it('joins the local and remote lists precisely on onRowsRendered', async () => {
                await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess']) // wait for data
                await expectLogic(logic).toMatchValues({
                    index: 0,
                    remoteItems: partial({ count: 156 }),
                    localItems: partial({ count: 1 }),
                    items: partial({ count: 157 }),
                })

                await expectLogic(logic, () =>
                    logic.actions.onRowsRendered({
                        startIndex: 30,
                        stopIndex: 40,
                        overscanStopIndex: 60,
                    })
                )
                    .toDispatchActions(['onRowsRendered'])
                    .toNotHaveDispatchedActions(['loadRemoteItems'])

                await expectLogic(logic, () =>
                    logic.actions.onRowsRendered({
                        startIndex: 80,
                        stopIndex: 100,
                        overscanStopIndex: 120,
                    })
                )
                    .toDispatchActions(['onRowsRendered', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                    .toMatchValues({
                        remoteItems: partial({ count: 156, results: mockEventDefinitions }),
                        localItems: partial({ count: 1 }),
                        items: partial({
                            count: 157,
                            results: [{ name: 'All events', value: null }, ...mockEventDefinitions],
                        }),
                    })
            })
        })
    })

    describe('transient empty responses are not pinned in the module cache', () => {
        let flakyLogic: ReturnType<typeof infiniteListLogic.build>
        let requestCounts: Record<string, number>

        beforeEach(() => {
            requestCounts = {}
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': ({ request }) => {
                        const url = new URL(request.url)
                        const search = url.searchParams.get('search') ?? ''
                        requestCounts[search] = (requestCounts[search] ?? 0) + 1
                        // Simulate a backend blip: the first fetch for this term comes back empty,
                        // later fetches surface the event that actually exists.
                        const results =
                            search === 'flaky_event'
                                ? requestCounts[search] === 1
                                    ? []
                                    : [{ ...mockEventDefinitions[0], name: 'flaky_event' }]
                                : mockEventDefinitions.filter((e) => e.name.includes(search))
                        return [200, { results, count: results.length }]
                    },
                },
            })
            initKeaTests()
            flakyLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'flakyList',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
            })
            flakyLogic.mount()
        })

        it('re-fetches the same query after an empty blip instead of serving a pinned blank', async () => {
            await expectLogic(flakyLogic).toDispatchActions(['loadRemoteItemsSuccess']) // initial mount

            // First search hits the blip and comes back empty.
            await expectLogic(flakyLogic, () => {
                flakyLogic.actions.setSearchQuery('flaky_event')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({ remoteItems: partial({ count: 0 }) })

            // Retrying the identical query must re-hit the backend (the empty was not cached) and
            // surface the event that exists — otherwise it would keep reading as "No results".
            await expectLogic(flakyLogic, () => {
                flakyLogic.actions.loadRemoteItems({ offset: 0, limit: 100 })
            })
                .toDispatchActions(['loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    remoteItems: partial({ results: partial([partial({ name: 'flaky_event' })]) }),
                })
        })
    })

    describe('page URL search in a picker that collapses URLs to a contains row', () => {
        beforeEach(() => {
            useMocks({
                get: {
                    '/api/environments/:team/events/values': [200, [{ name: 'https://example.com/pricing' }]],
                },
            })
        })

        it.each([
            { kind: 'a plain word', query: 'pricing', offeredInAllTab: false },
            { kind: 'a path', query: '/pricing', offeredInAllTab: true },
            { kind: 'a domain', query: 'example.com', offeredInAllTab: true },
        ])(
            'offers the URL contains row for $kind on the URL tab, and in the All tab only when it looks like a URL',
            async ({ query, offeredInAllTab }) => {
                const urlLogic = logicWith({
                    listGroupType: TaxonomicFilterGroupType.PageviewUrls,
                    taxonomicGroupTypes: [TaxonomicFilterGroupType.PageviewUrls],
                    collapseUrlsToContainsRow: true,
                })

                await expectLogic(urlLogic, () => {
                    urlLogic.actions.setSearchQuery(query)
                }).toDispatchActions(['setSearchQuery', 'loadRemoteItemsSuccess'])

                expect(urlLogic.values.items.results).toHaveLength(1)
                expect(urlLogic.values.topMatchesForQuery).toHaveLength(offeredInAllTab ? 1 : 0)
            }
        )
    })

    it('reports each property list load with its phase and whether the cache answered it', async () => {
        const captureSpy = jest.spyOn(posthog, 'capture')
        logic = logicWith({
            listGroupType: TaxonomicFilterGroupType.EventProperties,
            taxonomicGroupTypes: [TaxonomicFilterGroupType.EventProperties],
        })
        await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess'])
        for (const query of ['misc', 'misc-1', 'misc']) {
            await expectLogic(logic, () => logic.actions.setSearchQuery(query)).toDispatchActions([
                'loadRemoteItemsSuccess',
            ])
        }

        const loads = captureSpy.mock.calls
            .filter(([event]) => event === 'taxonomy list loaded')
            .map(([, props]) => props)
        expect(loads).toEqual([
            expect.objectContaining({ picker: 'taxonomic_filter', kind: 'event', phase: 'open', cache: 'miss' }),
            expect.objectContaining({ phase: 'search', cache: 'miss' }),
            expect.objectContaining({ phase: 'search', cache: 'miss' }),
            expect.objectContaining({ phase: 'search', cache: 'hit' }),
        ])
        captureSpy.mockRestore()
    })

    describe('unmounting clears the shared api cache', () => {
        it('does not keep serving a cached response after the list unmounts', async () => {
            let requestCount = 0
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': ({ request }) => {
                        const url = new URL(request.url)
                        if (url.searchParams.get('search') === 'cached_event') {
                            requestCount += 1
                        }
                        return [200, { results: [{ ...mockEventDefinitions[0], name: 'cached_event' }], count: 1 }]
                    },
                },
            })
            initKeaTests()
            const firstLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'cacheList',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
            })
            firstLogic.mount()
            await expectLogic(firstLogic, () => {
                firstLogic.actions.setSearchQuery('cached_event')
            }).toDispatchActions(['loadRemoteItemsSuccess'])
            expect(requestCount).toBe(1)

            firstLogic.unmount()

            const secondLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'cacheList2',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
            })
            secondLogic.mount()
            await expectLogic(secondLogic, () => {
                secondLogic.actions.setSearchQuery('cached_event')
            }).toDispatchActions(['loadRemoteItemsSuccess'])
            expect(requestCount).toBe(2)
        })
    })

    describe('switching tabs reconciles a stale remote list', () => {
        let staleLogic: ReturnType<typeof infiniteListLogic.build>
        let surveyRequestCount: number

        // The first 'survey' fetch deliberately 500s — silence the loader error log.
        beforeEach(silenceKeaLoadersErrors)
        afterEach(resumeKeaLoadersErrors)

        beforeEach(() => {
            surveyRequestCount = 0
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': ({ request }) => {
                        const url = new URL(request.url)
                        const search = url.searchParams.get('search') ?? ''
                        if (search === 'survey') {
                            surveyRequestCount += 1
                            // First fetch is cut short (a transient client-side failure stands in for
                            // an in-flight debounced load a tab switch cancels). The event exists.
                            if (surveyRequestCount === 1) {
                                return [500, { detail: 'transient error' }]
                            }
                            const results = [{ ...mockEventDefinitions[0], name: 'Survey Responded' }]
                            return [200, { results, count: results.length }]
                        }
                        const results = mockEventDefinitions.filter((e) => e.name.includes(search))
                        return [200, { results, count: results.length }]
                    },
                },
            })
            initKeaTests()
            clearApiCache()
            staleLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'staleTabList',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events, TaxonomicFilterGroupType.Actions],
                showNumericalPropsOnly: false,
            })
            staleLogic.mount()
        })

        it('re-fetches the current query when the cached remote results are stale for it', async () => {
            await expectLogic(staleLogic).toDispatchActions(['loadRemoteItemsSuccess']) // initial empty-query load

            // The search is cut short, leaving the tab on its stale empty-query results even
            // though "Survey Responded" exists for this term.
            await expectLogic(staleLogic, () => {
                staleLogic.actions.setSearchQuery('survey')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsFailure'])
                .toFinishAllListeners()
            expect(staleLogic.values.remoteItems.searchQuery).not.toBe('survey')

            // Switching category tabs must reconcile the stale tab against the active query rather
            // than leaving it on a false "No results".
            await expectLogic(staleLogic, () => {
                staleLogic.actions.setActiveTab(TaxonomicFilterGroupType.Actions)
            })
                .toDispatchActions(['loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    remoteItems: partial({
                        searchQuery: 'survey',
                        results: partial([partial({ name: 'Survey Responded' })]),
                    }),
                })
        })

        it('does not re-fetch when the tab is already fresh for the current query', async () => {
            await expectLogic(staleLogic, () => {
                staleLogic.actions.setSearchQuery('event')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toFinishAllListeners()
                .toMatchValues({ remoteItems: partial({ searchQuery: 'event' }) })

            // The cached remote query already matches, so a tab switch must not trigger a
            // redundant reload.
            await expectLogic(staleLogic, () => {
                staleLogic.actions.setActiveTab(TaxonomicFilterGroupType.Actions)
            })
                .toDispatchActions(['setActiveTab'])
                .toNotHaveDispatchedActions(['loadRemoteItems'])
        })
    })

    describe('remote fetch failure settles the list', () => {
        // Every fetch deliberately 500s — silence the loader error log.
        beforeEach(silenceKeaLoadersErrors)
        afterEach(resumeKeaLoadersErrors)

        it('surfaces the error state instead of spinning forever or claiming no results', async () => {
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': () => [500, { detail: 'server error' }],
                },
            })
            initKeaTests()
            const captureSpy = jest.spyOn(posthog, 'capture')
            const failingLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'failingList',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
            })
            failingLogic.mount()
            await expectLogic(failingLogic, () => {
                failingLogic.actions.setSearchQuery('user_signed_up')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsFailure'])
                .toFinishAllListeners()
                .toMatchValues({
                    showLoadingState: false,
                    // A failure must not read as "this event doesn't exist" - that sends people
                    // hunting for a tracking bug instead of retrying.
                    showEmptyState: false,
                    showErrorState: true,
                    remoteFetchForbidden: false,
                })

            const failedCalls = captureSpy.mock.calls.filter((c) => c[0] === 'taxonomic filter fetch failed')
            expect(failedCalls).toHaveLength(1)
            expect(failedCalls[0][1]).toMatchObject({
                groupType: TaxonomicFilterGroupType.Events,
                searchQuery: 'user_signed_up',
                forbidden: false,
            })
        })

        it.each([
            { code: 'permission_denied', forbidden: true },
            { code: 'feature_flag_required', forbidden: false },
        ])('marks a 403 with code $code as forbidden: $forbidden', async ({ code, forbidden }) => {
            useMocks({
                get: {
                    '/api/projects/:team/feature_flags': () => [403, { detail: 'denied', code }],
                },
            })
            initKeaTests()
            const captureSpy = jest.spyOn(posthog, 'capture')
            const forbiddenLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'forbiddenList',
                listGroupType: TaxonomicFilterGroupType.FeatureFlags,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.FeatureFlags],
                showNumericalPropsOnly: false,
            })
            forbiddenLogic.mount()
            await expectLogic(forbiddenLogic, () => {
                forbiddenLogic.actions.setSearchQuery('my-flag')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsFailure'])
                .toFinishAllListeners()
                .toMatchValues({
                    showErrorState: true,
                    remoteFetchForbidden: forbidden,
                })

            const failedCalls = captureSpy.mock.calls.filter((c) => c[0] === 'taxonomic filter fetch failed')
            expect(failedCalls).toHaveLength(1)
            expect(failedCalls[0][1]).toMatchObject({
                groupType: TaxonomicFilterGroupType.FeatureFlags,
                forbidden,
            })
        })

        it('captures a fetch failure on the initial empty-query load too', async () => {
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': () => [500, { detail: 'server error' }],
                },
            })
            initKeaTests()
            const captureSpy = jest.spyOn(posthog, 'capture')
            const failingLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'failingEmptyList',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
            })
            failingLogic.mount()
            // `showErrorState` is not asserted: with an empty query the picker can fall back to a
            // recent or pinned row, so a failed fetch does not always show as an error in the UI.
            await expectLogic(failingLogic)
                .toDispatchActions(['loadRemoteItems', 'loadRemoteItemsFailure'])
                .toFinishAllListeners()

            const failedCalls = captureSpy.mock.calls.filter((c) => c[0] === 'taxonomic filter fetch failed')
            expect(failedCalls).toHaveLength(1)
            expect(failedCalls[0][1]).toMatchObject({
                groupType: TaxonomicFilterGroupType.Events,
                searchQuery: '',
            })
        })

        it('captures a fetch failure from a list that feeds the open "All" tab', async () => {
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': () => [500, { detail: 'server error' }],
                },
            })
            initKeaTests()
            const captureSpy = jest.spyOn(posthog, 'capture')
            // The shape of every property filter picker: an aggregate "All" tab in front of the
            // groups it aggregates. No list is the active tab when the picker opens.
            const groupTypes = [
                TaxonomicFilterGroupType.Events,
                TaxonomicFilterGroupType.EventProperties,
                TaxonomicFilterGroupType.SuggestedFilters,
            ]
            const filterLogic = taxonomicFilterLogic({
                taxonomicFilterLogicKey: 'allTabFailure',
                taxonomicGroupTypes: groupTypes,
            })
            filterLogic.mount()
            let eventsList!: ReturnType<typeof infiniteListLogic.build>
            for (const groupType of groupTypes) {
                const listLogic = infiniteListLogic({
                    taxonomicFilterLogicKey: 'allTabFailure',
                    listGroupType: groupType,
                    taxonomicGroupTypes: groupTypes,
                    showNumericalPropsOnly: false,
                })
                listLogic.mount()
                if (groupType === TaxonomicFilterGroupType.Events) {
                    eventsList = listLogic
                }
            }
            expect(filterLogic.values.activeTab).toBe(TaxonomicFilterGroupType.SuggestedFilters)

            await expectLogic(eventsList)
                .toDispatchActions(['loadRemoteItems', 'loadRemoteItemsFailure'])
                .toFinishAllListeners()

            const failedCalls = captureSpy.mock.calls.filter((c) => c[0] === 'taxonomic filter fetch failed')
            expect(failedCalls).toHaveLength(1)
            expect(failedCalls[0][1]).toMatchObject({
                groupType: TaxonomicFilterGroupType.Events,
                searchQuery: '',
            })
        })

        // Group names go out over the query endpoint instead of the list endpoint, so they need
        // the abort signal wired separately - without it the watchdog fires against a controller
        // nobody is listening to and the list keeps spinning.
        const hangingListCases: { label: string; listGroupType: TaxonomicFilterGroupType; mocks: Mocks }[] = [
            {
                label: 'a list endpoint',
                listGroupType: TaxonomicFilterGroupType.Events,
                mocks: {
                    get: { '/api/projects/:team/event_definitions': () => new Promise(() => {}) },
                },
            },
            {
                label: 'a group name query',
                listGroupType: `${TaxonomicFilterGroupType.GroupNamesPrefix}_0` as TaxonomicFilterGroupType,
                mocks: {
                    get: {
                        '/api/projects/:team/groups_types': [
                            { group_type: 'organization', group_type_index: 0, name_singular: null, name_plural: null },
                        ],
                    },
                    post: { '/api/environments/:team_id/query/': () => new Promise(() => {}) },
                },
            },
        ]

        it.each(hangingListCases)('gives up on $label that never responds', async ({ listGroupType, mocks }) => {
            useMocks(mocks)
            initKeaTests()
            jest.useFakeTimers()
            try {
                const hangingLogic = infiniteListLogic({
                    taxonomicFilterLogicKey: 'hangingList',
                    listGroupType,
                    taxonomicGroupTypes: [listGroupType],
                    showNumericalPropsOnly: false,
                })
                hangingLogic.mount()
                // Let the group type list arrive, so a group name list resolves its group index
                // and takes the query path rather than falling back to the list endpoint.
                await jest.advanceTimersByTimeAsync(1)
                hangingLogic.actions.setSearchQuery('user_signed_up')

                // Past the debounce, so the request is in flight rather than still queued.
                await jest.advanceTimersByTimeAsync(600)
                expect(hangingLogic.values.showLoadingState).toBe(true)

                await jest.advanceTimersByTimeAsync(30000)
                expect(hangingLogic.values.showErrorState).toBe(true)
            } finally {
                jest.useRealTimers()
            }
        })

        it('leaves a search that legitimately found nothing alone once the request timeout elapses', async () => {
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': () => [200, { results: [], count: 0 }],
                },
            })
            initKeaTests()
            jest.useFakeTimers()
            try {
                const emptyLogic = infiniteListLogic({
                    taxonomicFilterLogicKey: 'emptyList',
                    listGroupType: TaxonomicFilterGroupType.Events,
                    taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                    showNumericalPropsOnly: false,
                })
                emptyLogic.mount()
                emptyLogic.actions.setSearchQuery('definitely_not_a_real_event')

                await jest.advanceTimersByTimeAsync(600)
                expect(emptyLogic.values.showEmptyState).toBe(true)

                // Well past the watchdog: it bounds a request in flight, and this one already
                // answered. "No results" must not decay into "couldn't load results".
                await jest.advanceTimersByTimeAsync(31000)
                expect(emptyLogic.values.showErrorState).toBe(false)
                expect(emptyLogic.values.showEmptyState).toBe(true)
            } finally {
                jest.useRealTimers()
            }
        })

        it.each([null, 'page_opened'])('clears the error state on retry after selecting %p', async (selectedEvent) => {
            let attempts = 0
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': ({ request }) => {
                        if (!new URL(request.url).searchParams.get('search')) {
                            return [200, { results: [{ name: 'page_opened', id: 'uuid-2' }], count: 1 }]
                        }
                        attempts += 1
                        return attempts === 1
                            ? [500, { detail: 'server error' }]
                            : [200, { results: [{ name: 'user_signed_up', id: 'uuid-1' }], count: 1 }]
                    },
                },
            })
            initKeaTests()
            const retryingLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'retryingList',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
                allowNonCapturedEvents: true,
                groupType: TaxonomicFilterGroupType.Events,
                value: selectedEvent,
            })
            retryingLogic.mount()
            if (selectedEvent) {
                await expectLogic(retryingLogic).toDispatchActions(['loadRemoteItemsSuccess']).toFinishAllListeners()
                expect(retryingLogic.values.results).toEqual(
                    expect.arrayContaining([expect.objectContaining({ name: selectedEvent })])
                )
            }
            await expectLogic(retryingLogic, () => {
                retryingLogic.actions.setSearchQuery('user_signed_up')
            })
                .toDispatchActions(['loadRemoteItemsFailure'])
                .toFinishAllListeners()
                .toMatchValues({
                    showErrorState: true,
                    showEmptyState: false,
                    showNonCapturedOption: false,
                    results: [],
                    value: selectedEvent,
                })

            await expectLogic(retryingLogic, () => {
                retryingLogic.actions.retryRemoteItems()
                expect(retryingLogic.values.results).toEqual([])
                expect(retryingLogic.values.showNonCapturedOption).toBe(false)
            })
                .toDispatchActions(['retryRemoteItems', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toFinishAllListeners()
                .toMatchValues({
                    showErrorState: false,
                    showEmptyState: false,
                    value: selectedEvent,
                })
            expect(retryingLogic.values.totalResultCount).toBeGreaterThan(0)
        })

        it('backgrounding the tab neither cancels the request nor fails a search that succeeded', async () => {
            let respond: ((response: [number, Record<string, any>]) => void) | undefined
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': () =>
                        new Promise<[number, Record<string, any>]>((resolve) => {
                            respond = resolve
                        }),
                },
            })
            initKeaTests()
            jest.useFakeTimers()
            try {
                const backgroundedLogic = infiniteListLogic({
                    taxonomicFilterLogicKey: 'backgroundedList',
                    listGroupType: TaxonomicFilterGroupType.Events,
                    taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                    showNumericalPropsOnly: false,
                })
                backgroundedLogic.mount()
                backgroundedLogic.actions.setSearchQuery('user_signed_up')

                // Past the debounce, so the request is in flight rather than still queued.
                await jest.advanceTimersByTimeAsync(600)
                expect(backgroundedLogic.values.showLoadingState).toBe(true)

                setTabHidden(true)
                expect(backgroundedLogic.cache.abortController.signal.aborted).toBe(false)

                setTabHidden(false)
                respond?.([200, { results: [{ name: 'user_signed_up', id: 'uuid-1' }], count: 1 }])
                await jest.advanceTimersByTimeAsync(1)

                // Well past the watchdog. Coming back to the tab must not arm a second watchdog
                // against the request that already answered, or a successful search decays into
                // "couldn't load results".
                await jest.advanceTimersByTimeAsync(31000)
                expect(backgroundedLogic.values.showErrorState).toBe(false)
                expect(backgroundedLogic.values.totalResultCount).toBeGreaterThan(0)
            } finally {
                jest.useRealTimers()
                setTabHidden(false)
            }
        })
    })

    describe('SuggestedFilters aggregate holds the empty state until sibling groups settle', () => {
        // Regression for the false "No results" flash while typing on the aggregated "All" tab.
        // That tab runs no fetch of its own, so it can only tell it has settled by watching its
        // sibling group lists. It used to gate solely on the transient `anyGroupLoading` boolean,
        // which dips false in the sub-render between a keystroke and the debounced sibling fetch —
        // surfacing `showEmptyState` for a query that does have matches. The fix adds an
        // `anyGroupStale` guard mirroring the per-list `remoteResultsAreFresh` gate: the empty
        // state must never show while a contributing group is stale for the current query.
        const groupTypes = [
            TaxonomicFilterGroupType.Events,
            TaxonomicFilterGroupType.EventProperties,
            TaxonomicFilterGroupType.SuggestedFilters,
        ]

        const mountAggregate = (): {
            suggested: ReturnType<typeof infiniteListLogic.build>
            tfl: ReturnType<typeof taxonomicFilterLogic.build>
        } => {
            const tfl = taxonomicFilterLogic({
                taxonomicFilterLogicKey: 'aggregate-freshness',
                taxonomicGroupTypes: groupTypes,
            })
            tfl.mount()
            let suggested: ReturnType<typeof infiniteListLogic.build> | undefined
            for (const gt of groupTypes) {
                const listLogic = infiniteListLogic({
                    taxonomicFilterLogicKey: 'aggregate-freshness',
                    listGroupType: gt,
                    taxonomicGroupTypes: groupTypes,
                    showNumericalPropsOnly: false,
                })
                listLogic.mount()
                if (gt === TaxonomicFilterGroupType.SuggestedFilters) {
                    suggested = listLogic
                }
            }
            return { suggested: suggested!, tfl }
        }

        it.each([
            ['browser', '$browser'],
            ['purchase', 'purchase_value'],
        ])('keeps matching results when extending and repeating %s', async (prefix, fullName) => {
            const { suggested, tfl } = mountAggregate()
            await expectLogic(suggested).toFinishAllListeners()

            for (const query of [prefix, fullName, prefix, prefix, fullName]) {
                await expectLogic(tfl, () => tfl.actions.setSearchQuery(query)).toFinishAllListeners()
                expect(tfl.values.anyGroupStale).toBe(false)
                expect(suggested.values.results).toEqual(
                    expect.arrayContaining([expect.objectContaining({ name: fullName })])
                )
                expect(suggested.values.showEmptyState).toBe(false)
            }
        })

        it('never shows "No results" while a sibling group is stale for a query that has matches', async () => {
            const { suggested, tfl } = mountAggregate()
            // Let the initial empty-query loads settle so every sibling starts fresh.
            await expectLogic(suggested).toFinishAllListeners()

            // The false-empty condition: the aggregate declaring an empty state in a frame where a
            // contributing group has not yet caught up to the current search query. Watching every
            // store transition (not just settled frames) catches the sub-render flash directly.
            const violations: string[] = []
            const unsubscribe = getContext().store.subscribe(() => {
                if (suggested.values.showEmptyState && suggested.values.searchQuery && tfl.values.anyGroupStale) {
                    violations.push(
                        `q="${suggested.values.searchQuery}" count=${suggested.values.totalListCount} anyGroupLoading=${tfl.values.anyGroupLoading}`
                    )
                }
            })

            // Type "browser" (matches the mock property $browser), extend to a non-matching query,
            // then backspace back to the matching one — each keystroke re-stales the siblings.
            for (const q of ['b', 'br', 'bro', 'brow', 'brows', 'browse', 'browser', 'browserzzz', 'browser']) {
                tfl.actions.setSearchQuery(q)
            }
            await expectLogic(suggested).toFinishAllListeners()
            unsubscribe()

            expect(violations).toEqual([])
            // Sanity: the query that has matches ends up showing them, not an empty state.
            expect(suggested.values.showEmptyState).toBe(false)
            expect(suggested.values.totalResultCount).toBeGreaterThan(0)
        })
    })

    describe('internal events local options filtering', () => {
        // The Internal Events group has multiple local options ("All internal events" plus
        // product filter options), so substring matching needs to cover both the meta option
        // and the concrete labels.
        let internalLogic: ReturnType<typeof infiniteListLogic.build>

        beforeEach(() => {
            internalLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'testListInternal',
                listGroupType: TaxonomicFilterGroupType.InternalEvents,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.InternalEvents],
                showNumericalPropsOnly: false,
            })
            internalLogic.mount()
        })

        it('shows all options when the search query is empty', async () => {
            await expectLogic(internalLogic)
                .toFinishAllListeners()
                .toMatchValues({
                    localItems: partial({
                        results: partial([partial({ name: 'All internal events' })]),
                    }),
                })
            expect(internalLogic.values.localItems.count).toBeGreaterThanOrEqual(1)
        })

        it('keeps "All internal events" when the search query matches it', async () => {
            await expectLogic(internalLogic, () => {
                internalLogic.actions.setSearchQuery('internal')
            })
                .toDispatchActions(['setSearchQuery'])
                .toFinishAllListeners()
                .toMatchValues({
                    localItems: partial({
                        results: partial([{ name: 'All internal events', value: null }]),
                    }),
                })
        })

        it('hides "All internal events" when the search query does not match any option', async () => {
            await expectLogic(internalLogic, () => {
                internalLogic.actions.setSearchQuery('mcp tool call')
            })
                .toDispatchActions(['setSearchQuery'])
                .toFinishAllListeners()
                .toMatchValues({
                    localItems: partial({
                        count: 0,
                        results: [],
                    }),
                })
        })

        it('keeps option labels when the search query matches them (case-insensitive)', async () => {
            await expectLogic(internalLogic, () => {
                internalLogic.actions.setSearchQuery('TEAM')
            })
                .toDispatchActions(['setSearchQuery'])
                .toFinishAllListeners()
            // "Team activity" is one of the default activity-log product filter options.
            const names = internalLogic.values.localItems.results.map((item: any) => item.name)
            expect(names).toContain('Team activity')
            expect(names).not.toContain('All internal events')
        })
    })

    describe('listGroupType with no matching built group', () => {
        let noGroupLogic: ReturnType<typeof infiniteListLogic.build>
        // A group-analytics index with no matching group type mapping, so `group` resolves to undefined.
        const groupsListType = `${TaxonomicFilterGroupType.GroupsPrefix}_55` as TaxonomicFilterGroupType

        beforeEach(() => {
            noGroupLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'testListNoGroup',
                listGroupType: groupsListType,
                taxonomicGroupTypes: [groupsListType],
                showNumericalPropsOnly: false,
            })
            noGroupLogic.mount()
        })

        it('returns empty localItems instead of throwing', async () => {
            await expectLogic(noGroupLogic)
                .toFinishAllListeners()
                .toMatchValues({
                    group: undefined,
                    localItems: partial({ count: 0, results: [] }),
                })
        })
    })

    describe('events a picker excludes', () => {
        const HIDDEN_EVENT = '$feature_flag_called'

        // The Pinned and Recent tabs filter against the caller's record rather than the Events
        // group's own list, so the hidden names have to reach that record for a pin saved before
        // the event was hidden to drop.
        it('folds the hidden names into the record the Recent and Pinned tabs read', () => {
            setFlagEvaluationsMode(FlagEvaluationsModeEnumApi.Number1)
            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'hidden-events',
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
            })
            listLogic.mount()
            expect(listLogic.values.excludedPropertiesWithHiddenEvents?.[TaxonomicFilterGroupType.Events]).toContain(
                HIDDEN_EVENT
            )
        })
    })

    // Transformation filters exclude `$exception` while allowing uncaptured events, so an excluded
    // name must never be offered as "not seen yet".
    describe('the "not seen yet" option and excluded names', () => {
        const EXCLUDED_EVENT = '$exception'

        it.each([
            [EXCLUDED_EVENT, false],
            ['checkout_started', true],
        ])('searching %p offers the option: %p', async (query, expected) => {
            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: `excluded-events-${query}`,
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
                allowNonCapturedEvents: true,
                excludedProperties: { [TaxonomicFilterGroupType.Events]: [EXCLUDED_EVENT] },
            })
            listLogic.mount()

            await expectLogic(listLogic, () => {
                listLogic.actions.setSearchQuery(query)
            })
                .toFinishAllListeners()
                .toMatchValues({ showNonCapturedOption: expected })
        })
    })

    describe('the "not seen yet" option per group', () => {
        it.each([
            ['offers', TaxonomicFilterGroupType.PersonProperties, 'plan_from_flags', {}, true],
            ['offers nothing for a defined name', TaxonomicFilterGroupType.PersonProperties, 'is_admin', {}, false],
            [
                'offers nothing when only events are allowed',
                TaxonomicFilterGroupType.PersonProperties,
                'plan_from_flags',
                { allowNonCapturedPersonProperties: false, allowNonCapturedEvents: true },
                false,
            ],
            ['offers nothing in the events group', TaxonomicFilterGroupType.Events, 'checkout_started', {}, false],
        ])('%s (%s, searching %p)', async (_, listGroupType, query, props, expected) => {
            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: `not-seen-per-group-${listGroupType}-${query}-${expected}`,
                listGroupType,
                taxonomicGroupTypes: [listGroupType],
                showNumericalPropsOnly: false,
                allowNonCapturedPersonProperties: true,
                ...props,
            })
            listLogic.mount()

            await expectLogic(listLogic, () => {
                listLogic.actions.setSearchQuery(query)
            })
                .toFinishAllListeners()
                .toMatchValues({ showNonCapturedOption: expected })
        })
    })

    // A hidden event is excluded by its label and case variants, not just its raw name, so a picker
    // that allows uncaptured events must not offer any of those forms as "not seen yet" — that would
    // commit a name no event carries and hide the explanation of the event's absence.
    describe('the "not seen yet" option and hidden events', () => {
        it.each([['$feature_flag_called'], ['$FEATURE_FLAG_CALLED'], ['Feature flag called']])(
            'does not offer the option when searching %p',
            async (query) => {
                setFlagEvaluationsMode(FlagEvaluationsModeEnumApi.Number1)
                const listLogic = infiniteListLogic({
                    taxonomicFilterLogicKey: `hidden-not-seen-${query}`,
                    listGroupType: TaxonomicFilterGroupType.Events,
                    taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                    showNumericalPropsOnly: false,
                    allowNonCapturedEvents: true,
                })
                listLogic.mount()

                await expectLogic(listLogic, () => {
                    listLogic.actions.setSearchQuery(query)
                })
                    .toFinishAllListeners()
                    .toMatchValues({ showNonCapturedOption: false })
            }
        )
    })

    describe('data warehouse pin lifecycle', () => {
        beforeEach(() => {
            const databaseLogic = databaseTableListLogic()
            databaseLogic.mount()
            databaseLogic.actions.loadDatabaseSuccess({
                tables: {
                    orders: {
                        id: 'orders',
                        name: 'orders',
                        type: 'data_warehouse',
                        format: 'Parquet',
                        url_pattern: '',
                        fields: {},
                    },
                    customers: {
                        id: 'customers',
                        name: 'customers',
                        type: 'data_warehouse',
                        format: 'Parquet',
                        url_pattern: '',
                        fields: {},
                    },
                },
                joins: [],
            } as any)

            dataWarehouseSettingsSceneLogic().mount()
        })

        it('reapplies the initial pin when the data warehouse tab becomes active again', async () => {
            const dataWarehouseLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'test-data-warehouse-list',
                listGroupType: TaxonomicFilterGroupType.DataWarehouse,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events, TaxonomicFilterGroupType.DataWarehouse],
                showNumericalPropsOnly: false,
                groupType: TaxonomicFilterGroupType.DataWarehouse,
                value: 'customers',
            })
            dataWarehouseLogic.mount()

            await expectLogic(dataWarehouseLogic).toMatchValues({
                index: 1,
                pinnedRowIndex: 1,
                hasAppliedInitialPin: true,
            })

            await expectLogic(dataWarehouseLogic, () => {
                dataWarehouseLogic.actions.setActiveTab(TaxonomicFilterGroupType.Events)
            }).toMatchValues({
                pinnedRowIndex: null,
                hasAppliedInitialPin: false,
            })

            await expectLogic(dataWarehouseLogic, () => {
                dataWarehouseLogic.actions.setActiveTab(TaxonomicFilterGroupType.DataWarehouse)
            }).toMatchValues({
                index: 1,
                pinnedRowIndex: 1,
                hasAppliedInitialPin: true,
            })
        })
    })

    describe('with optionsFromProp', () => {
        beforeEach(() => {
            logic = infiniteListLogic({
                taxonomicFilterLogicKey: 'testList',
                listGroupType: TaxonomicFilterGroupType.Wildcards,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events, TaxonomicFilterGroupType.Actions],
                showNumericalPropsOnly: false,
                optionsFromProp: {
                    wildcard: [{ name: 'first' }, { name: 'second' }],
                },
            })
            logic.mount()
        })

        it('doesnt call loadRemoteItems on mount, loads results locally', async () => {
            await expectLogic(logic)
                .toDispatchActions([])
                .toMatchValues({
                    results: partial([partial({ name: 'first' }), partial({ name: 'second' })]),
                })
        })

        it('prefers the caller options over the default options of a group', async () => {
            // The internal event properties group defaults to activity log keys; a destination trigger
            // for another internal event passes its own keys.
            const internalLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'testInternalList',
                listGroupType: TaxonomicFilterGroupType.InternalEventProperties,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.InternalEventProperties],
                showNumericalPropsOnly: false,
                optionsFromProp: {
                    [TaxonomicFilterGroupType.InternalEventProperties]: [{ name: 'priority' }, { name: 'repo_slug' }],
                },
            })
            internalLogic.mount()

            await expectLogic(internalLogic).toMatchValues({
                results: [partial({ name: 'priority' }), partial({ name: 'repo_slug' })],
            })
            internalLogic.unmount()
        })
    })

    it('filters local data warehouse person properties to numeric ones when requested', async () => {
        const databaseLogic = databaseTableListLogic()
        databaseLogic.mount()
        databaseLogic.actions.loadDatabaseSuccess({
            tables: {
                companies: {
                    id: 'companies',
                    name: 'companies',
                    type: 'data_warehouse',
                    format: 'Parquet',
                    url_pattern: '',
                    fields: {
                        revenue: {
                            name: 'revenue',
                            hogql_value: 'companies.revenue',
                            type: 'integer',
                            schema_valid: true,
                        },
                        name: {
                            name: 'name',
                            hogql_value: 'companies.name',
                            type: 'string',
                            schema_valid: true,
                        },
                    },
                },
            },
            joins: [],
        } as any)

        const joinsLogicInstance = joinsLogic()
        joinsLogicInstance.mount()
        joinsLogicInstance.actions.loadJoinsSuccess([
            {
                id: 'join-1',
                source_table_name: 'persons',
                joining_table_name: 'companies',
                field_name: 'company',
            },
        ])

        const logicWithProps = infiniteListLogic({
            taxonomicFilterLogicKey: 'test-data-warehouse-person-properties',
            listGroupType: TaxonomicFilterGroupType.DataWarehousePersonProperties,
            taxonomicGroupTypes: [TaxonomicFilterGroupType.DataWarehousePersonProperties],
            showNumericalPropsOnly: true,
        })
        logicWithProps.mount()

        await expectLogic(logicWithProps).toMatchValues({
            localItems: {
                count: 1,
                results: [
                    partial({ id: 'company.revenue', name: 'company: revenue', property_type: PropertyType.Numeric }),
                ],
                searchQuery: '',
            },
        })
    })

    describe('expandable list of event properties', () => {
        beforeEach(() => {
            logic = infiniteListLogic({
                taxonomicFilterLogicKey: 'testList',
                listGroupType: TaxonomicFilterGroupType.EventProperties,
                eventNames: ['$pageview'],
                taxonomicGroupTypes: [TaxonomicFilterGroupType.EventProperties],
                showNumericalPropsOnly: false,
            })
            logic.mount()
        })

        it('shows a scoped search failure even when the full count succeeds', async () => {
            useMocks({
                get: {
                    '/api/projects/:team/property_definitions': ({ request }) => {
                        const url = new URL(request.url)
                        if (url.searchParams.get('search') === 'device') {
                            return url.searchParams.has('filter_by_event_names')
                                ? [500, { detail: 'server error' }]
                                : [200, { results: [{ name: '$device_type' }], count: 9 }]
                        }
                        return [200, { results: [{ name: '$browser' }], count: 1 }]
                    },
                },
            })
            await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess']).toFinishAllListeners()
            silenceKeaLoadersErrors()
            try {
                await expectLogic(logic, () => logic.actions.setSearchQuery('device'))
                    .toDispatchActions(['loadRemoteItemsFailure'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        expandedCount: 9,
                        isExpandable: false,
                        results: [],
                        showErrorState: true,
                        showEmptyState: false,
                    })
            } finally {
                resumeKeaLoadersErrors()
            }
        })

        it.each([200, 500])('reveals scoped results before the full count returns %s', async (status) => {
            let resolveCount!: (response: [number, { count: number; results: { name: string }[] }]) => void
            useMocks({
                get: {
                    '/api/projects/:team/property_definitions': ({ request }) => {
                        const url = new URL(request.url)
                        if (
                            url.searchParams.get('search') === 'browser' &&
                            !url.searchParams.has('filter_by_event_names')
                        ) {
                            return new Promise((resolve) => {
                                resolveCount = resolve
                            })
                        }
                        return [200, { results: [{ name: '$browser', id: 'browser' }], count: 1 }]
                    },
                },
            })
            await expectLogic(logic, () => logic.actions.setSearchQuery('browser'))
                .toDispatchActions(['loadRemoteItemsSuccess'])
                .toMatchValues({
                    remoteItems: partial({ searchQuery: 'browser', count: 1 }),
                    isLoading: false,
                    isExpandable: false,
                    expandedCountResultLoading: true,
                })
            const visibleResults = logic.values.results
            const selectedIndex = logic.values.index
            await expectLogic(logic, () => resolveCount([status, { count: 9, results: [{ name: '$browser' }] }]))
                .toDispatchActions(['loadExpandedCountSuccess'])
                .toMatchValues({
                    isLoading: false,
                    isExpandable: status === 200,
                    expandedCount: status === 200 ? 9 : 0,
                    results: visibleResults,
                    index: selectedIndex,
                })
        })

        it('setting search query filters events', async () => {
            await expectLogic(logic, () => {
                logic.actions.setSearchQuery('browser')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    searchQuery: 'browser',
                    isExpandable: true,
                    isExpanded: false,
                    isExpandableButtonSelected: false,
                    totalResultCount: 1,
                    totalExtraCount: 1,
                    totalListCount: 2,
                    expandedCount: 2,
                    remoteItems: partial({
                        count: 1,
                        results: partial([partial({ name: '$browser', is_seen_on_filtered_events: true })]),
                    }),
                })

            await expectLogic(logic, () => {
                logic.actions.expand()
            })
                .toDispatchActions(['expand', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    searchQuery: 'browser',
                    isExpandable: false,
                    isExpanded: true,
                    isExpandableButtonSelected: false,
                    totalResultCount: 2,
                    totalExtraCount: 0,
                    totalListCount: 2,
                    expandedCount: 0,
                    remoteItems: partial({
                        count: 2,
                        results: partial([
                            partial({ name: '$browser', is_seen_on_filtered_events: true }),
                            partial({ name: 'browser_no_dollar_not_on_event', is_seen_on_filtered_events: false }),
                        ]),
                    }),
                })

            // remains extended after extending once
            await expectLogic(logic, () => {
                logic.actions.setSearchQuery('bro')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    searchQuery: 'bro',
                    isExpandable: false,
                    isExpanded: true,
                    isExpandableButtonSelected: false,
                    totalResultCount: 2,
                    totalExtraCount: 0,
                    totalListCount: 2,
                    expandedCount: 0,
                    remoteItems: partial({
                        count: 2,
                        results: partial([
                            partial({ name: '$browser', is_seen_on_filtered_events: true }),
                            partial({ name: 'browser_no_dollar_not_on_event', is_seen_on_filtered_events: false }),
                        ]),
                    }),
                })
        })

        it('moving up selects expansion button', async () => {
            await expectLogic(logic, () => {
                logic.actions.setSearchQuery('browser')
            })
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    searchQuery: 'browser',
                    isExpandable: true,
                    isExpanded: false,
                    isExpandableButtonSelected: false,
                    totalResultCount: 1,
                    totalExtraCount: 1,
                    totalListCount: 2,
                    expandedCount: 2,
                    index: 0,
                    remoteItems: partial({
                        count: 1,
                        results: partial([partial({ name: '$browser', is_seen_on_filtered_events: true })]),
                    }),
                })

            await expectLogic(logic, () => {
                logic.actions.moveUp()
            }).toMatchValues({ index: 1, isExpandableButtonSelected: true })

            await expectLogic(logic, () => {
                logic.actions.selectSelected()
            })
                .toDispatchActions(['selectSelected', 'expand', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toMatchValues({
                    searchQuery: 'browser',
                    isExpandable: false,
                    isExpanded: true,
                    isExpandableButtonSelected: false,
                    totalResultCount: 2,
                    totalExtraCount: 0,
                    totalListCount: 2,
                    expandedCount: 0,
                    remoteItems: partial({
                        count: 2,
                        results: partial([
                            partial({ name: '$browser', is_seen_on_filtered_events: true }),
                            partial({ name: 'browser_no_dollar_not_on_event', is_seen_on_filtered_events: false }),
                        ]),
                    }),
                })
        })
    })

    it('searches autocapture elements using posthog property', async () => {
        const logicWithProps = infiniteListLogic({
            taxonomicFilterLogicKey: 'test-element-list',
            listGroupType: TaxonomicFilterGroupType.Elements,
            taxonomicGroupTypes: [TaxonomicFilterGroupType.Elements],
            showNumericalPropsOnly: false,
        })
        logicWithProps.mount()

        await expectLogic(logicWithProps, () => logicWithProps.actions.setSearchQuery('css')).toMatchValues({
            localItems: { count: 1, results: [{ name: 'selector' }], searchQuery: 'css' },
        })
    })

    describe('keyword shortcuts', () => {
        let keySuffix = 0
        const mountEventsLogic = (enableKeywordShortcuts: boolean): ReturnType<typeof infiniteListLogic.build> => {
            // Unique key per test so kea doesn't hand us a logic instance that was already mounted
            // with a previous test's mock data.
            keySuffix += 1
            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: `keywordShortcutsTest-${enableKeywordShortcuts}-${keySuffix}`,
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
                enableKeywordShortcuts,
            })
            listLogic.mount()
            return listLogic
        }

        it('surfaces matching shortcut items when enableKeywordShortcuts is true', async () => {
            const listLogic = mountEventsLogic(true)

            await expectLogic(listLogic, () => listLogic.actions.setSearchQuery('click'))
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toFinishAllListeners()
                .toMatchValues({
                    leadingSearchItems: partial([
                        partial({
                            _type: 'quick_filter',
                            name: 'Click (autocapture)',
                            filterValue: 'click',
                            eventName: '$autocapture',
                        }),
                    ]),
                })
        })

        it('places shortcuts at the TOP of the list so they are prominent and Enter picks them', async () => {
            const listLogic = mountEventsLogic(true)
            await expectLogic(listLogic).toDispatchActions(['loadRemoteItemsSuccess']).toFinishAllListeners()

            await expectLogic(listLogic, () => listLogic.actions.setSearchQuery('click'))
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toFinishAllListeners()

            // First result is the shortcut; real matches follow.
            const results = listLogic.values.items.results
            expect(results[0]).toMatchObject({ _type: 'quick_filter', filterValue: 'click' })
        })

        it('contributes shortcuts to topMatchesForQuery so they flow into the SuggestedFilters aggregate', async () => {
            const listLogic = mountEventsLogic(true)
            await expectLogic(listLogic).toDispatchActions(['loadRemoteItemsSuccess']).toFinishAllListeners()

            await expectLogic(listLogic, () => listLogic.actions.setSearchQuery('click'))
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toFinishAllListeners()

            const topMatches = listLogic.values.topMatchesForQuery
            expect(topMatches[0]).toMatchObject({ _type: 'quick_filter', filterValue: 'click' })
        })

        it.each([
            {
                name: 'places a hidden event stand-in ahead of the remote matches',
                excludedProperties: undefined,
                expectStandIn: true,
            },
            {
                name: 'offers no stand-in for an event the caller excludes',
                excludedProperties: { [TaxonomicFilterGroupType.Events]: ['$feature_flag_called'] },
                expectStandIn: false,
            },
        ])('$name', async ({ excludedProperties, expectStandIn }) => {
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': [
                        200,
                        {
                            results: [{ id: 'uuid-flag-enrolled', name: 'feature flag enrolled', tags: [] }],
                            count: 1,
                        },
                    ],
                },
            })
            keySuffix += 1
            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: `hiddenEventStandInTest-${keySuffix}`,
                listGroupType: TaxonomicFilterGroupType.Events,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events],
                showNumericalPropsOnly: false,
                offerHiddenEventStandIns: true,
                excludedProperties,
            })
            listLogic.mount()

            await expectLogic(listLogic, () => listLogic.actions.setSearchQuery('feature flag'))
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toFinishAllListeners()

            const results = listLogic.values.items.results
            expect(results.filter(isHiddenEventStandIn)).toHaveLength(expectStandIn ? 1 : 0)
            expect(isHiddenEventStandIn(results[0])).toBe(expectStandIn)
            expect(results).toContainEqual(expect.objectContaining({ name: 'feature flag enrolled' }))
        })

        it('returns no shortcut items when enableKeywordShortcuts is false', async () => {
            const listLogic = mountEventsLogic(false)

            await expectLogic(listLogic, () => listLogic.actions.setSearchQuery('click'))
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toFinishAllListeners()
                .toMatchValues({
                    leadingSearchItems: [],
                })
        })

        it('returns no shortcut items when the search query does not match a keyword', async () => {
            const listLogic = mountEventsLogic(true)

            await expectLogic(listLogic, () => listLogic.actions.setSearchQuery('xyzabc'))
                .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                .toFinishAllListeners()
                .toMatchValues({
                    leadingSearchItems: [],
                })
        })
    })

    describe('`taxonomic filter empty result` capture', () => {
        // Every list runs the same search in parallel — without an active-tab gate, one keystroke
        // can fire 4-8 empty events from background tabs the user never sees. Pin the gate.
        const taxonomicFilterLogicKey = 'emptyResultGateTest'
        const props = {
            taxonomicFilterLogicKey,
            taxonomicGroupTypes: [TaxonomicFilterGroupType.Events, TaxonomicFilterGroupType.EventProperties],
            showNumericalPropsOnly: false,
        }

        it.each([
            {
                name: 'fires when the empty list is the active tab',
                activeTab: TaxonomicFilterGroupType.Events,
                listGroupType: TaxonomicFilterGroupType.Events,
                expectFire: true,
            },
            {
                name: 'does not fire when the empty list is a background tab',
                activeTab: TaxonomicFilterGroupType.EventProperties,
                listGroupType: TaxonomicFilterGroupType.Events,
                expectFire: false,
            },
            {
                name: 'does not fire when a hidden event stand-in answers the search',
                activeTab: TaxonomicFilterGroupType.Events,
                listGroupType: TaxonomicFilterGroupType.Events,
                expectFire: false,
                searchQuery: 'feature flag',
                offerHiddenEventStandIns: true,
            },
            {
                name: 'fires when stand-ins are offered but none matches the search',
                activeTab: TaxonomicFilterGroupType.Events,
                listGroupType: TaxonomicFilterGroupType.Events,
                expectFire: true,
                offerHiddenEventStandIns: true,
            },
        ])(
            '$name',
            async ({
                activeTab,
                listGroupType,
                expectFire,
                searchQuery = 'mcp tool call',
                offerHiddenEventStandIns,
            }) => {
                const captureSpy = jest.spyOn(posthog, 'capture')

                const parent = taxonomicFilterLogic({ ...props, offerHiddenEventStandIns })
                parent.mount()
                parent.actions.setActiveTab(activeTab)

                const listLogic = infiniteListLogic({ ...props, offerHiddenEventStandIns, listGroupType })
                listLogic.mount()

                // Tripwire: the gate reads `isActiveTab` from the parent. If anyone refactors
                // `isActiveTab` to be self-contained, this assertion catches it before the
                // empty-result expectations silently start passing for the wrong reason.
                expect(listLogic.values.isActiveTab).toBe(activeTab === listGroupType)

                await expectLogic(listLogic, () => listLogic.actions.setSearchQuery(searchQuery))
                    .toDispatchActions(['setSearchQuery', 'loadRemoteItems', 'loadRemoteItemsSuccess'])
                    .toFinishAllListeners()

                const emptyCalls = captureSpy.mock.calls.filter((c) => c[0] === 'taxonomic filter empty result')
                if (expectFire) {
                    expect(emptyCalls).toHaveLength(1)
                    expect(emptyCalls[0][1]).toMatchObject({
                        scope: 'category',
                        groupType: listGroupType,
                        searchQuery,
                    })
                } else {
                    expect(emptyCalls).toHaveLength(0)
                }
            }
        )
    })

    describe('suggested list dedupes pinned against recents', () => {
        beforeEach(() => {
            localStorage.clear()
        })

        afterEach(() => {
            localStorage.clear()
        })

        const seedRecentAndPins = (): void => {
            const recentLogic = recentTaxonomicFiltersLogic.build()
            recentLogic.mount()
            recentLogic.actions.recordRecentFilter({
                groupType: TaxonomicFilterGroupType.EventProperties,
                groupName: 'Event properties',
                value: '$current_url',
                item: { name: '$current_url' },
            })
            const pinnedLogic = taxonomicFilterPinnedPropertiesLogic.build()
            pinnedLogic.mount()
            pinnedLogic.actions.togglePin(
                TaxonomicFilterGroupType.EventProperties,
                'Event properties',
                '$current_url',
                {
                    name: '$current_url',
                }
            )
            pinnedLogic.actions.togglePin(TaxonomicFilterGroupType.EventProperties, 'Event properties', '$browser', {
                name: '$browser',
            })
            // Guards against default-pin seeding turning the first togglePin into an
            // unpin, which would make the dedupe assertions pass vacuously.
            expect(pinnedLogic.values.pinnedFilters.map((f) => f.value)).toEqual(['$current_url', '$browser'])
        }

        const mountSuggestedList = (): ReturnType<typeof infiniteListLogic.build> => {
            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'recents-pinned-dedupe-test',
                listGroupType: TaxonomicFilterGroupType.SuggestedFilters,
                taxonomicGroupTypes: [
                    TaxonomicFilterGroupType.EventProperties,
                    TaxonomicFilterGroupType.SuggestedFilters,
                ],
                showNumericalPropsOnly: false,
            })
            listLogic.mount()
            return listLogic
        }

        const pinnedValues = (results: unknown[]): unknown[] =>
            results.filter((item) => hasPinnedContext(item)).map((item) => item._pinnedContext.value)

        it.each([
            { description: 'in the idle prefix', searchQuery: '', expectedPinned: ['$browser'] },
            { description: 'in search matches', searchQuery: 'current', expectedPinned: [] },
        ])(
            'shows an item that is both recent and pinned once, under recents: $description',
            async ({ searchQuery, expectedPinned }) => {
                seedRecentAndPins()
                const listLogic = mountSuggestedList()

                if (searchQuery) {
                    listLogic.actions.setSearchQuery(searchQuery)
                    await expectLogic(listLogic).toDispatchActions(['setSearchQuery'])
                }

                const results = listLogic.values.items.results
                expect(pinnedValues(results)).toEqual(expectedPinned)
                expect(
                    results.filter(
                        (item) => hasRecentContext(item) && item._recentContext.sourceValue === '$current_url'
                    )
                ).toHaveLength(1)
            }
        )

        // A stand-in has no id, so its recent row keeps only its name and the Events getter can't read a value from it.
        it('commits the recorded value when Enter selects a recent row with no id', async () => {
            const recentLogic = recentTaxonomicFiltersLogic.build()
            recentLogic.mount()
            recentLogic.actions.recordRecentFilter({
                groupType: TaxonomicFilterGroupType.Events,
                groupName: 'Events',
                value: '$feature_flag_called',
                item: { name: '$feature_flag_called' },
            })
            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'recent-without-id-test',
                listGroupType: TaxonomicFilterGroupType.SuggestedFilters,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events, TaxonomicFilterGroupType.SuggestedFilters],
                showNumericalPropsOnly: false,
            })
            listLogic.mount()
            const index = listLogic.values.items.results.findIndex(
                (item) => hasRecentContext(item) && item._recentContext.sourceValue === '$feature_flag_called'
            )
            expect(index).toBeGreaterThanOrEqual(0)

            await expectLogic(listLogic, () => {
                listLogic.actions.setIndex(index)
                listLogic.actions.selectSelected()
            }).toDispatchActions([
                ({ type, payload }) =>
                    type === listLogic.actionTypes.selectItem && payload.value === '$feature_flag_called',
            ])
        })
    })

    describe('committed selection promotion', () => {
        beforeEach(() => {
            localStorage.clear()
        })

        afterEach(() => {
            localStorage.clear()
        })

        const mountSuggestedList = (props: Record<string, any>): ReturnType<typeof infiniteListLogic.build> =>
            logicWith({
                listGroupType: TaxonomicFilterGroupType.SuggestedFilters,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events, TaxonomicFilterGroupType.SuggestedFilters],
                ...props,
            })

        it.each([
            ['keeps the catch-all item first by default', undefined, ['All events', 'search term'], 'All events'],
            ['puts the selected series first when requested', true, ['search term', 'All events'], 'search term'],
        ])('%s', async (_description, promoteSelectedItemToFirstPosition, expectedNames, expectedSelectedName) => {
            logic = logicWith({
                value: 'search term',
                groupType: TaxonomicFilterGroupType.Events,
                promoteSelectedItemToFirstPosition,
            })
            await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess'])
            expect(logic.values.results.slice(0, 2).map((item) => (item as { name?: string })?.name)).toEqual(
                expectedNames
            )
            expect((logic.values.selectedItem as { name?: string } | undefined)?.name).toBe(expectedSelectedName)
        })

        it('statically inserts the committed selection while its row is not yet loaded', async () => {
            logic = logicWith({ value: 'zzz custom event', groupType: TaxonomicFilterGroupType.Events })
            await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess'])
            expect((logic.values.results[0] as { name?: string })?.name).toBe('All events')
            expect(logic.values.results[1]).toMatchObject({
                name: 'zzz custom event',
                group: TaxonomicFilterGroupType.Events,
            })
            // the synthetic is counted so the windowed loader's row math stays consistent:
            // 1 local ("All events") + 156 remote + 1 synthetic
            expect(logic.values.items.count).toBe(158)
        })

        it('hands off from the synthetic row to the real row once its page loads, without duplicating it', async () => {
            // 'misc-150-generated' sits past the first page (100 rows) of the 156-row mock list
            logic = logicWith({ value: 'misc-150-generated', groupType: TaxonomicFilterGroupType.Events })
            await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess'])
            expect(logic.values.results[1]).toMatchObject({
                name: 'misc-150-generated',
                group: TaxonomicFilterGroupType.Events,
            })

            // scrolling to the hole after the loaded page must fetch the true remote offset
            // (display index minus local rows minus the synthetic), completing the list
            await expectLogic(logic, () =>
                logic.actions.onRowsRendered({ startIndex: 90, stopIndex: 110, overscanStopIndex: 130 })
            ).toDispatchActions(['loadRemoteItems', 'loadRemoteItemsSuccess'])

            const results = logic.values.results
            expect(logic.values.items.count).toBe(157)
            expect(results).toHaveLength(157)
            expect(results.every((item) => item != null)).toBe(true)
            // the real row (it has an id; the synthetic doesn't) floats, the synthetic is gone
            expect(results[1]).toMatchObject({ name: 'misc-150-generated', id: 'uuid-150-foobar' })
            expect(results.filter((item) => (item as { name?: string })?.name === 'misc-150-generated')).toHaveLength(1)
        })

        it('fetches the true remote offset when a stand-in row leads a paginated search', async () => {
            const matches = Array.from({ length: 150 }, (_, i) => ({
                id: `uuid-feature-flag-${i}`,
                name: `feature flag event ${i}`,
                tags: [],
            }))
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': ({ request }) => {
                        const url = new URL(request.url)
                        const offset = Number(url.searchParams.get('offset'))
                        const limit = Number(url.searchParams.get('limit'))
                        return [200, { results: matches.slice(offset, offset + limit), count: matches.length }]
                    },
                },
            })
            logic = logicWith({
                taxonomicFilterLogicKey: 'stand-in-pagination-test',
                offerHiddenEventStandIns: true,
            })
            await expectLogic(logic, () => logic.actions.setSearchQuery('feature flag')).toDispatchActions([
                'loadRemoteItemsSuccess',
            ])
            expect(isHiddenEventStandIn(logic.values.results[0])).toBe(true)

            await expectLogic(logic, () =>
                logic.actions.onRowsRendered({ startIndex: 90, stopIndex: 110, overscanStopIndex: 130 })
            ).toDispatchActions([
                (action) => action.type === logic.actionTypes.loadRemoteItems && action.payload.offset === 100,
                'loadRemoteItemsSuccess',
            ])
            expect(logic.values.results.filter((item) => item == null)).toHaveLength(0)
        })

        it('leaves relevance ordering alone while searching', async () => {
            logic = logicWith({ value: 'other event', groupType: TaxonomicFilterGroupType.Events })
            await expectLogic(logic).toDispatchActions(['loadRemoteItemsSuccess'])
            await expectLogic(logic, () => logic.actions.setSearchQuery('event')).toDispatchActions([
                'loadRemoteItemsSuccess',
            ])
            const names = logic.values.results.map((item) => (item as { name?: string })?.name)
            expect(names).toContain('other event')
            expect(names.indexOf('other event')).toBeGreaterThan(0)
        })

        it('floats a matching recent to the top of the suggested list without duplicating it', async () => {
            const recentLogic = recentTaxonomicFiltersLogic.build()
            recentLogic.mount()
            recentLogic.actions.recordRecentFilter({
                groupType: TaxonomicFilterGroupType.Events,
                groupName: 'Events',
                value: 'event1',
                item: { name: 'event1' },
            })
            recentLogic.actions.recordRecentFilter({
                groupType: TaxonomicFilterGroupType.Events,
                groupName: 'Events',
                value: 'test event',
                item: { name: 'test event' },
            })

            const listLogic = mountSuggestedList({ value: 'event1', groupType: TaxonomicFilterGroupType.Events })
            await expectLogic(listLogic).toFinishAllListeners()

            const results = listLogic.values.results
            expect(hasRecentContext(results[0]) && results[0]._recentContext.sourceValue).toBe('event1')
            expect(results.filter((item) => (item as { name?: string })?.name === 'event1')).toHaveLength(1)
        })

        it.each([
            {
                description: 'default events group',
                taxonomicGroupTypes: undefined,
                value: '$pageview',
                groupType: TaxonomicFilterGroupType.Events,
            },
            {
                description: 'name-keyed property group, so the round-trip guard still passes',
                taxonomicGroupTypes: [
                    TaxonomicFilterGroupType.EventProperties,
                    TaxonomicFilterGroupType.SuggestedFilters,
                ],
                value: '$browser',
                groupType: TaxonomicFilterGroupType.EventProperties,
            },
        ])(
            'prepends a synthetic selected row keyed by the raw value when the selection is not visible ($description)',
            async ({ taxonomicGroupTypes, value, groupType }) => {
                const listLogic = mountSuggestedList(
                    taxonomicGroupTypes ? { taxonomicGroupTypes, value, groupType } : { value, groupType }
                )
                await expectLogic(listLogic).toFinishAllListeners()
                expect(listLogic.values.results[0]).toMatchObject({ name: String(value), group: groupType })
            }
        )

        it('skips the synthetic row for id-keyed groups where only the raw id could render', async () => {
            const listLogic = mountSuggestedList({
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Cohorts, TaxonomicFilterGroupType.SuggestedFilters],
                value: 5,
                groupType: TaxonomicFilterGroupType.Cohorts,
            })
            await expectLogic(listLogic).toFinishAllListeners()
            expect(listLogic.values.results).toEqual([])
        })

        it('does not synthesize a row when groupType is the meta Suggested filters group itself', async () => {
            // Callers like ActionFilterRow open the popover with `groupType={SuggestedFilters}`
            // while `value` is the real committed event/action — that meta type must never be
            // treated as the selection's source group, or the synthetic row round-trips through
            // the wrong group and `onChange` can't map it back to a real entity type.
            const listLogic = mountSuggestedList({
                value: 'some_event',
                groupType: TaxonomicFilterGroupType.SuggestedFilters,
            })
            await expectLogic(listLogic).toFinishAllListeners()
            expect(listLogic.values.results.some((item) => (item as { name?: string })?.name === 'some_event')).toBe(
                false
            )
        })

        it('does not synthesize a blank row for an empty-string selection', async () => {
            // '' round-trips through `getValue` for name/value-keyed groups, so without the
            // empty-string guard a blank, clickable synthetic row would land at row 0 and
            // re-commit '' on click.
            const listLogic = mountSuggestedList({ value: '', groupType: TaxonomicFilterGroupType.Events })
            await expectLogic(listLogic).toFinishAllListeners()
            expect(listLogic.values.results.some((item) => (item as { value?: unknown })?.value === '')).toBe(false)
        })
    })

    describe('contextFilteredRecentItems', () => {
        // Generic wrapper around hasRecentContext so .filter() preserves the input type
        // (the production type guard uses `unknown` which TS can't narrow through Array.filter).
        const onlyWithRecentContext = <T>(
            item: T
        ): item is T & {
            _recentContext: { sourceGroupType: TaxonomicFilterGroupType; propertyFilter?: { value?: any } }
        } => hasRecentContext(item)

        // Recent cohort filters can carry any operator the user previously chose elsewhere
        // (insights, recordings, etc). Feature flag release conditions intentionally hide
        // the operator dropdown for cohorts (only `in` is supported), so a non-`in` recent
        // must not surface there — otherwise the picker would offer an option the
        // surrounding UI is hiding. Hosts express this via excludedOperators.
        const recentCohortIn = {
            name: 'Power Users',
            _recentContext: {
                sourceGroupType: TaxonomicFilterGroupType.Cohorts,
                sourceGroupName: 'Cohorts',
                propertyFilter: {
                    type: PropertyFilterType.Cohort,
                    key: 'id',
                    value: 1,
                    operator: PropertyOperator.In,
                    cohort_name: 'Power Users',
                },
            },
        }
        const recentCohortNotIn = {
            name: 'Trial Users',
            _recentContext: {
                sourceGroupType: TaxonomicFilterGroupType.Cohorts,
                sourceGroupName: 'Cohorts',
                propertyFilter: {
                    type: PropertyFilterType.Cohort,
                    key: 'id',
                    value: 2,
                    operator: PropertyOperator.NotIn,
                    cohort_name: 'Trial Users',
                },
            },
        }
        const recentEventProperty = {
            name: '$browser',
            _recentContext: {
                sourceGroupType: TaxonomicFilterGroupType.EventProperties,
                sourceGroupName: 'Event properties',
                propertyFilter: {
                    type: PropertyFilterType.Event,
                    key: '$browser',
                    value: 'Chrome',
                    operator: PropertyOperator.Exact,
                },
            },
        }

        const seedRecents = (items: Record<string, any>[]): void => {
            const recentLogic = recentTaxonomicFiltersLogic.build()
            recentLogic.mount()
            for (const item of items) {
                recentLogic.actions.recordRecentFilter({
                    groupType: item._recentContext.sourceGroupType,
                    groupName: item._recentContext.sourceGroupName,
                    value: item._recentContext.propertyFilter.value,
                    item: { name: item.name },
                    propertyFilter: item._recentContext.propertyFilter,
                })
            }
        }

        it('hides recents whose operator is excluded for their source group', () => {
            seedRecents([recentCohortIn, recentCohortNotIn, recentEventProperty])

            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'flag-recents-test',
                listGroupType: TaxonomicFilterGroupType.RecentFilters,
                taxonomicGroupTypes: [
                    TaxonomicFilterGroupType.Cohorts,
                    TaxonomicFilterGroupType.EventProperties,
                    TaxonomicFilterGroupType.RecentFilters,
                ],
                showNumericalPropsOnly: false,
                excludedOperators: { [TaxonomicFilterGroupType.Cohorts]: [PropertyOperator.NotIn] },
            })
            listLogic.mount()

            const filtered = listLogic.values.contextFilteredRecentItems
            const cohortValues = filtered
                .filter(onlyWithRecentContext)
                .filter(
                    (i) =>
                        i._recentContext.sourceGroupType === TaxonomicFilterGroupType.Cohorts &&
                        i._recentContext.propertyFilter
                )
                .map((i) => i._recentContext.propertyFilter?.value)
            expect(cohortValues).toEqual([1])
            expect(filtered.some((i) => 'name' in i && i.name === '$browser')).toBe(true)
        })

        it('surfaces a bare key alongside each complete recent in value mode', () => {
            seedRecents([recentEventProperty])

            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'recents-bare-key-test',
                listGroupType: TaxonomicFilterGroupType.RecentFilters,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.EventProperties, TaxonomicFilterGroupType.RecentFilters],
                showNumericalPropsOnly: false,
            })
            listLogic.mount()

            const items = listLogic.values.contextFilteredRecentItems.filter(onlyWithRecentContext)
            expect(items).toHaveLength(2)
            expect(items[0]._recentContext.propertyFilter).toBeUndefined()
            expect(items[1]._recentContext.propertyFilter).not.toBeUndefined()
        })

        it('keeps cohort recents whose operator is undefined even when excludedOperators is set', () => {
            const recentCohortNoOperator = {
                name: 'Static Users',
                _recentContext: {
                    sourceGroupType: TaxonomicFilterGroupType.Cohorts,
                    sourceGroupName: 'Cohorts',
                    propertyFilter: {
                        type: PropertyFilterType.Cohort,
                        key: 'id',
                        value: 3,
                        operator: undefined,
                        cohort_name: 'Static Users',
                    },
                },
            }
            seedRecents([recentCohortIn, recentCohortNoOperator, recentCohortNotIn])

            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'flag-recents-no-op-test',
                listGroupType: TaxonomicFilterGroupType.RecentFilters,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Cohorts, TaxonomicFilterGroupType.RecentFilters],
                showNumericalPropsOnly: false,
                excludedOperators: { [TaxonomicFilterGroupType.Cohorts]: [PropertyOperator.NotIn] },
            })
            listLogic.mount()

            const cohortValues = listLogic.values.contextFilteredRecentItems
                .filter(onlyWithRecentContext)
                .filter((i) => i._recentContext.sourceGroupType === TaxonomicFilterGroupType.Cohorts)
                .map((i) => i._recentContext.propertyFilter?.value)
            // The undefined-operator recent stays (1 + 3); the explicit NotIn (2) is hidden.
            expect(cohortValues).toEqual(expect.arrayContaining([1, 3]))
            expect(cohortValues).not.toContain(2)
        })

        it('keeps all recents when excludedOperators is not set', () => {
            seedRecents([recentCohortIn, recentCohortNotIn])

            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'insight-recents-test',
                listGroupType: TaxonomicFilterGroupType.RecentFilters,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Cohorts, TaxonomicFilterGroupType.RecentFilters],
                showNumericalPropsOnly: false,
            })
            listLogic.mount()

            const cohortValues = listLogic.values.contextFilteredRecentItems
                .filter(onlyWithRecentContext)
                .filter((i) => i._recentContext.sourceGroupType === TaxonomicFilterGroupType.Cohorts)
                .map((i) => i._recentContext.propertyFilter?.value)
            expect(cohortValues).toEqual(expect.arrayContaining([1, 2]))
        })

        it('hides a recent whose value is excluded for its source group (logs group-by drops `message`)', () => {
            // The logs group-by picker excludes `message`, but a `message contains …` search is
            // recorded as a recent under Log attributes — it must not leak back into the Recent tab.
            const recentLogic = recentTaxonomicFiltersLogic.build()
            recentLogic.mount()
            recentLogic.actions.recordRecentFilter({
                groupType: TaxonomicFilterGroupType.LogAttributes,
                groupName: 'Log attributes',
                value: 'message',
                item: { name: 'message' },
                propertyFilter: {
                    type: PropertyFilterType.Log,
                    key: 'message',
                    value: 'blah',
                    operator: PropertyOperator.IContains,
                },
            })
            recentLogic.actions.recordRecentFilter({
                groupType: TaxonomicFilterGroupType.LogAttributes,
                groupName: 'Log attributes',
                value: 'level',
                item: { name: 'level' },
            })

            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'logs-group-by-recents-test',
                listGroupType: TaxonomicFilterGroupType.RecentFilters,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.LogAttributes, TaxonomicFilterGroupType.RecentFilters],
                showNumericalPropsOnly: false,
                excludedProperties: { [TaxonomicFilterGroupType.LogAttributes]: ['message'] },
                selectingKeyOnly: true,
            })
            listLogic.mount()

            const names = listLogic.values.contextFilteredRecentItems
                .filter((i) => 'name' in i)
                .map((i) => (i as { name: string }).name)
            expect(names).not.toContain('message')
            expect(names).toContain('level')
        })

        it('hides a pinned value that is excluded for its source group', () => {
            // A pin outlives the picker it was made in, so without this the Pinned tab is a second
            // door to selecting a value the exclusion forbids.
            const pinnedLogic = taxonomicFilterPinnedPropertiesLogic.build()
            pinnedLogic.mount()
            pinnedLogic.actions.togglePin(TaxonomicFilterGroupType.Events, 'Events', '$exception', {
                name: '$exception',
            })
            pinnedLogic.actions.togglePin(TaxonomicFilterGroupType.Events, 'Events', 'checkout_started', {
                name: 'checkout_started',
            })

            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'pinned-excluded-test',
                listGroupType: TaxonomicFilterGroupType.PinnedFilters,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Events, TaxonomicFilterGroupType.PinnedFilters],
                showNumericalPropsOnly: false,
                excludedProperties: { [TaxonomicFilterGroupType.Events]: ['$exception'] },
            })
            listLogic.mount()

            const names = listLogic.values.contextFilteredPinnedItems
                .filter((i) => 'name' in i)
                .map((i) => (i as { name: string }).name)
            expect(names).not.toContain('$exception')
            expect(names).toContain('checkout_started')
        })

        it('preserves sourceValue on recent Persons items so the row resolves the correct distinct_id', () => {
            // Persons items are stored stripped ({name, id?}) — distinct_ids is not persisted.
            // The fix in InfiniteListRow falls back to _recentContext.sourceValue instead of
            // calling Persons.getValue (which would return undefined). This test asserts that
            // sourceValue is recorded correctly at storage time so the fallback has something to use.
            const recentLogic = recentTaxonomicFiltersLogic.build()
            recentLogic.mount()
            recentLogic.actions.recordRecentFilter({
                groupType: TaxonomicFilterGroupType.Persons,
                groupName: 'Persons',
                value: 'user-distinct-id',
                item: { name: 'Jane Doe' },
            })

            const listLogic = infiniteListLogic({
                taxonomicFilterLogicKey: 'persons-recents-test',
                listGroupType: TaxonomicFilterGroupType.RecentFilters,
                taxonomicGroupTypes: [TaxonomicFilterGroupType.Persons, TaxonomicFilterGroupType.RecentFilters],
                showNumericalPropsOnly: false,
            })
            listLogic.mount()

            const personItems = listLogic.values.contextFilteredRecentItems
                .filter(onlyWithRecentContext)
                .filter((i) => i._recentContext.sourceGroupType === TaxonomicFilterGroupType.Persons)

            expect(personItems).toHaveLength(1)
            expect((personItems[0] as any)._recentContext.sourceValue).toBe('user-distinct-id')
        })
    })
})
