import { MOCK_TEAM_ID, api } from 'lib/api.mock'

import { combineUrl, router } from 'kea-router'
import { expectLogic, partial } from 'kea-test-utils'
import posthog from 'posthog-js'

import { EVENT_DEFINITIONS_PER_PAGE, FEATURE_FLAGS, PROPERTY_DEFINITIONS_PER_EVENT } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { eventDefinitionsTableLogic } from 'scenes/data-management/events/eventDefinitionsTableLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { mockEvent, mockEventDefinitions, mockEventPropertyDefinitions } from '~/test/mocks'
import { EventDefinition, EventDefinitionType } from '~/types'

describe('eventDefinitionsTableLogic', () => {
    let logic: ReturnType<typeof eventDefinitionsTableLogic.build>
    const startingUrl = `api/projects/${MOCK_TEAM_ID}/event_definitions${
        combineUrl('', {
            limit: EVENT_DEFINITIONS_PER_PAGE,
            search: '',
            ordering: 'event',
            event_type: EventDefinitionType.Event,
        }).search
    }`

    beforeEach(async () => {
        useMocks({
            get: {
                '/api/projects/:team/event_definitions': ({ request }) => {
                    const url = new URL(request.url)
                    const limit = url.searchParams.get('limit')
                    const offset = url.searchParams.get('offset')

                    if (limit === '50' && !offset) {
                        return [
                            200,
                            {
                                results: mockEventDefinitions.slice(0, 50),
                                count: 50,
                                previous: null,
                                next: `api/projects/${MOCK_TEAM_ID}/event_definitions${
                                    combineUrl(url.pathname, {
                                        limit: 50,
                                        offset: 50,
                                        event_type: EventDefinitionType.Event,
                                    }).search
                                }`,
                            },
                        ]
                    }
                    if (limit === '50' && offset === '50') {
                        return [
                            200,
                            {
                                results: mockEventDefinitions.slice(50, 56),
                                count: 6,
                                previous: `api/projects/${MOCK_TEAM_ID}/event_definitions${
                                    combineUrl(url.pathname, {
                                        limit: 50,
                                        event_type: EventDefinitionType.Event,
                                    }).search
                                }`,
                                next: null,
                            },
                        ]
                    }
                },
                '/api/projects/:team/property_definitions': ({ request }) => {
                    const url = new URL(request.url)
                    const limit = url.searchParams.get('limit')
                    const offset = url.searchParams.get('offset')

                    if (limit === '5' && !offset) {
                        return [
                            200,
                            {
                                results: mockEventPropertyDefinitions.slice(0, 5),
                                count: 5,
                                previous: null,
                                next: `api/projects/${MOCK_TEAM_ID}/property_definitions${
                                    combineUrl(url.pathname, {
                                        ...url.searchParams,
                                        limit: 5,
                                        offset: 5,
                                    }).search
                                }`,
                            },
                        ]
                    }
                    if (limit === '5' && offset === '5') {
                        return [
                            200,
                            {
                                results: mockEventPropertyDefinitions.slice(5, 8),
                                count: 3,
                                previous: `api/projects/${MOCK_TEAM_ID}/property_definitions${
                                    combineUrl(url.pathname, {
                                        ...url.searchParams,
                                        limit: 5,
                                        offset: undefined,
                                    }).search
                                }`,
                                next: null,
                            },
                        ]
                    }
                },
                '/api/environments/:team_id/events': ({ request }) => {
                    const url = new URL(request.url)
                    if (
                        url.searchParams.get('limit') === '1' &&
                        url.searchParams.get('event') === 'event_with_example'
                    ) {
                        return [
                            200,
                            {
                                results: [
                                    {
                                        ...mockEvent,
                                        properties: {
                                            ...mockEvent.properties,
                                            $browser: 'Chrome',
                                            prop1: { plan: 'scale', seats: [1, 2] },
                                            purchase_value: 'x'.repeat(300),
                                        },
                                    },
                                ],
                                next: null,
                            },
                        ]
                    }
                    if (url.searchParams.get('limit') === '1') {
                        return [200, { results: [mockEvent], next: null }]
                    }
                },
            },
        })
        initKeaTests()
        await expectLogic(organizationLogic)
            .toFinishAllListeners()
            .toDispatchActions(['loadCurrentOrganizationSuccess'])
        jest.spyOn(api, 'get')
        api.get.mockClear()
        logic = eventDefinitionsTableLogic({
            key: '1',
            syncWithUrl: true,
        })
        logic.mount()
    })

    describe('request timing', () => {
        const listRequests = (): unknown[][] =>
            api.get.mock.calls.filter(([url]) => String(url).includes('/event_definitions'))

        beforeEach(() => {
            logic.unmount()
            jest.useFakeTimers()
            api.get.mockClear()
        })

        afterEach(() => {
            jest.useRealTimers()
            featureFlagLogic.actions.setFeatureFlags([], {})
        })

        it.each<[string, Record<string, string>]>([
            ['a bare URL', {}],
            ['a search in the URL', { event: 'checkout' }],
        ])('sends one request at once when the page opens on %s', async (_, searchParams) => {
            router.actions.push(urls.eventDefinitions(), searchParams)
            logic = eventDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()

            expect(listRequests()).toHaveLength(1)

            await jest.advanceTimersByTimeAsync(1000)
            expect(listRequests()).toHaveLength(1)
        })

        it.each([
            [false, {}],
            [true, { [FEATURE_FLAGS.DEFINITION_USAGE_SECTION]: true }],
        ])('asks for query usage only behind its flag (%s)', (expected, flags) => {
            featureFlagLogic.actions.setFeatureFlags(Object.keys(flags), flags)
            router.actions.push(urls.eventDefinitions())
            logic = eventDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()

            expect(listRequests().map(([url]) => String(url).includes('include=query_usage'))).toEqual([expected])
        })

        it('loads the list again with query usage when the flag turns on after the first request', async () => {
            router.actions.push(urls.eventDefinitions())
            logic = eventDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()
            await expectLogic(logic)
                .toDispatchActions(['loadEventDefinitionsSuccess'])
                .toMatchValues({ queryUsageRequested: false })

            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.DEFINITION_USAGE_SECTION], {
                [FEATURE_FLAGS.DEFINITION_USAGE_SECTION]: true,
            })

            await expectLogic(logic)
                .toDispatchActions(['loadEventDefinitionsSuccess'])
                .toMatchValues({ queryUsageRequested: true })
            expect(listRequests().map(([url]) => String(url).includes('include=query_usage'))).toEqual([false, true])
        })

        it.each([
            [false, {}],
            [true, { [FEATURE_FLAGS.DEFINITION_USAGE_SECTION]: true }],
        ])('sorts by query usage and keeps only stale events only behind its flag (%s)', (expected, flags) => {
            featureFlagLogic.actions.setFeatureFlags(Object.keys(flags), flags)
            router.actions.push(urls.eventDefinitions(), { ordering: '-query_usage', only_stale: 'true' })
            logic = eventDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()

            const [url] = listRequests().map(([requestUrl]) => String(requestUrl))
            expect([url.includes('ordering=-query_usage'), url.includes('only_stale=true')]).toEqual([
                expected,
                expected,
            ])
        })

        it.each([
            ['the list has results', false],
            ['the list is empty', true],
        ])('waits for typing in the search box to pause, then sends one request when %s', async (_, emptyList) => {
            router.actions.push(urls.eventDefinitions())
            logic = eventDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()
            await jest.advanceTimersByTimeAsync(1000)
            if (emptyList) {
                logic.actions.loadEventDefinitionsSuccess({ count: 0, results: [] })
            }
            api.get.mockClear()

            logic.actions.setFilters({ event: 'chec' })
            logic.actions.setFilters({ event: 'checkout' })
            await jest.advanceTimersByTimeAsync(200 - 1)
            expect(listRequests()).toHaveLength(0)

            await jest.advanceTimersByTimeAsync(1)
            expect(listRequests()).toEqual([[expect.stringContaining('search=checkout')]])
        })
    })

    describe('event definitions', () => {
        it('load event definitions on navigate and cache', async () => {
            const capture = jest.spyOn(posthog, 'capture')
            const url = urls.eventDefinitions()
            router.actions.push(url)
            await expectLogic(logic)
                .toDispatchActions([
                    router.actionCreators.push(url),
                    'loadEventDefinitions',
                    'loadEventDefinitionsSuccess',
                ])
                .toMatchValues({
                    eventDefinitions: partial({
                        count: 50,
                        results: mockEventDefinitions.slice(0, 50),
                        previous: null,
                        next: `api/projects/${MOCK_TEAM_ID}/event_definitions?limit=50&offset=50&event_type=event`,
                    }),
                })

            expect(capture).toHaveBeenCalledWith(
                'event definitions page load succeeded',
                expect.objectContaining({ num_results: 50 })
            )
            capture.mockRestore()

            // Check cache directly
            expect(logic.cache.apiCache).toMatchObject({
                [startingUrl]: expect.objectContaining({
                    count: 50,
                }),
            })

            expect(api.get).toHaveBeenCalledTimes(1)
            expect(api.get).toHaveBeenCalledWith(startingUrl)

            await expectLogic(logic, () => {
                logic.actions.loadEventDefinitions(startingUrl)
            }).toDispatchActions(['loadEventDefinitions', 'loadEventDefinitionsSuccess'])

            // Doesn't call api.get again
            expect(api.get).toHaveBeenCalledTimes(1)
        })

        it('pagination forwards and backwards', async () => {
            const url = urls.eventDefinitions()
            router.actions.push(url)
            await expectLogic(logic)
                .toDispatchActions([
                    router.actionCreators.push(url),
                    'loadEventDefinitions',
                    'loadEventDefinitionsSuccess',
                ])
                .toMatchValues({
                    eventDefinitions: partial({
                        count: 50,
                        next: `api/projects/${MOCK_TEAM_ID}/event_definitions?limit=50&offset=50&event_type=event`,
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(1)
            // Forwards
            await expectLogic(logic, () => {
                logic.actions.loadEventDefinitions(
                    `api/projects/${MOCK_TEAM_ID}/event_definitions?limit=50&offset=50&event_type=event`
                )
            })
                .toDispatchActions(['loadEventDefinitions', 'loadEventDefinitionsSuccess'])
                .toFinishAllListeners()
                .toMatchValues({
                    eventDefinitions: partial({
                        count: 6,
                        previous: `api/projects/${MOCK_TEAM_ID}/event_definitions?limit=50&event_type=event`,
                        next: null,
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(2)
            // Backwards
            await expectLogic(logic, () => {
                logic.actions.loadEventDefinitions(startingUrl)
            })
                .toDispatchActions(['loadEventDefinitions', 'loadEventDefinitionsSuccess'])
                .toMatchValues({
                    eventDefinitions: partial({
                        count: 50,
                        next: `api/projects/${MOCK_TEAM_ID}/event_definitions?limit=50&offset=50&event_type=event`,
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(2)
        })

        it('bulk verify clears hidden and a scheduled delete, like the server', async () => {
            router.actions.push(urls.eventDefinitions())
            await expectLogic(logic).toDispatchActions(['loadEventDefinitionsSuccess'])

            const key = logic.values.eventDefinitions.current as string
            const [verifiedRow, unverifiedRow] = logic.values.eventDefinitions.results
            const scheduled = { hidden: true, scheduled_deletion_at: '2026-03-31T14:00:00Z' }
            logic.cache.apiCache[key] = {
                ...logic.cache.apiCache[key],
                results: logic.cache.apiCache[key].results.map((d: EventDefinition) =>
                    d.id === verifiedRow.id || d.id === unverifiedRow.id ? { ...d, ...scheduled } : d
                ),
            }
            logic.cache.bulkVerifiedCacheKey = key

            logic.actions.applyBulkVerifiedUpdates([
                { id: verifiedRow.id, verified: true },
                { id: unverifiedRow.id, verified: false },
            ])

            const results = logic.values.eventDefinitions.results
            expect(results.find((d) => d.id === verifiedRow.id)).toMatchObject({
                verified: true,
                hidden: false,
                scheduled_deletion_at: null,
            })
            // Unverifying leaves the event hidden, so its delete stays scheduled
            expect(results.find((d) => d.id === unverifiedRow.id)).toMatchObject({ verified: false, ...scheduled })
        })

        it.each([
            [false, {}],
            [true, { [FEATURE_FLAGS.EVENT_DEFINITIONS_BULK_HIDE]: true }],
        ])('offers bulk hide only behind its flag (%s)', async (expected, flags) => {
            featureFlagLogic.actions.setFeatureFlags(Object.keys(flags), flags)
            router.actions.push(urls.eventDefinitions())
            await expectLogic(logic).toDispatchActions(['loadEventDefinitionsSuccess'])
            await expectLogic(logic, () => {
                logic.actions.setFilters({ verified: true }, false)
            }).toDispatchActions(['loadEventDefinitionsSuccess'])

            expect(logic.values.showVerifiedFilter).toBe(true)
            expect(logic.values.showBulkHide).toBe(expected)
        })

        it('bulk hide on a search shows the new state after clearing the search', async () => {
            router.actions.push(urls.eventDefinitions())
            await expectLogic(logic).toDispatchActions(['loadEventDefinitionsSuccess'])

            const target = logic.values.eventDefinitions.results[0]
            const hiddenIds = new Set<string>()
            useMocks({
                get: {
                    '/api/projects/:team/event_definitions': () => [
                        200,
                        {
                            results: mockEventDefinitions
                                .slice(0, 50)
                                .map((d) => (hiddenIds.has(d.id) ? { ...d, hidden: true } : d)),
                            count: 50,
                            previous: null,
                            next: null,
                        },
                    ],
                },
                post: {
                    '/api/projects/:team/event_definitions/bulk_update_hidden/': () => {
                        hiddenIds.add(target.id)
                        return [200, { updated: [{ id: target.id, hidden: true }], skipped: [] }]
                    },
                },
            })

            await expectLogic(logic, () => {
                logic.actions.setFilters({ event: target.name }, false)
            }).toDispatchActions(['loadEventDefinitionsSuccess'])
            await expectLogic(logic, () => {
                logic.actions.bulkUpdateHidden({ ids: [target.id], hidden: true })
            }).toDispatchActions(['bulkUpdateHiddenSuccess'])
            await expectLogic(logic, () => {
                logic.actions.setFilters({ event: '' }, false)
            }).toDispatchActions(['loadEventDefinitionsSuccess'])

            expect(logic.values.eventDefinitions.results.find((d) => d.id === target.id)).toMatchObject({
                hidden: true,
            })
        })

        it('bulk hide unverifies and bulk unhide clears a scheduled delete, like the server', async () => {
            router.actions.push(urls.eventDefinitions())
            await expectLogic(logic).toDispatchActions(['loadEventDefinitionsSuccess'])

            const key = logic.values.eventDefinitions.current as string
            const [hideRow, unhideRow] = logic.values.eventDefinitions.results
            logic.cache.apiCache[key] = {
                ...logic.cache.apiCache[key],
                results: logic.cache.apiCache[key].results.map((d: EventDefinition) =>
                    d.id === hideRow.id
                        ? {
                              ...d,
                              verified: true,
                              verified_by: 'user-uuid',
                              verified_at: '2026-03-01T14:00:00Z',
                              hidden: false,
                          }
                        : d.id === unhideRow.id
                          ? { ...d, hidden: true, scheduled_deletion_at: '2026-03-31T14:00:00Z' }
                          : d
                ),
            }
            logic.cache.bulkHiddenCacheKey = key

            logic.actions.applyBulkHiddenUpdates([
                { id: hideRow.id, hidden: true },
                { id: unhideRow.id, hidden: false },
            ])

            const results = logic.values.eventDefinitions.results
            expect(results.find((d) => d.id === hideRow.id)).toMatchObject({
                hidden: true,
                verified: false,
                verified_by: undefined,
                verified_at: undefined,
            })
            expect(results.find((d) => d.id === unhideRow.id)).toMatchObject({
                hidden: false,
                scheduled_deletion_at: null,
            })
        })
    })

    describe('property definitions', () => {
        const eventDefinition = mockEventDefinitions[0]
        const propertiesStartingUrl = `api/projects/${MOCK_TEAM_ID}/property_definitions${
            combineUrl('', {
                limit: PROPERTY_DEFINITIONS_PER_EVENT,
                event_names: ['event1'],
                exclude_core_properties: true,
                filter_by_event_names: true,
                is_feature_flag: false,
            }).search
        }`
        const url = urls.eventDefinitions()

        beforeEach(() => {
            router.actions.push(url)
        })

        it('load property definitions and cache', async () => {
            await expectLogic(logic, () => {
                logic.actions.loadPropertiesForEvent(eventDefinition)
            })
                .toDispatchActionsInAnyOrder([
                    router.actionCreators.push(url),
                    'loadEventDefinitions',
                    'loadEventDefinitionsSuccess',
                    'loadPropertiesForEvent',
                    'loadPropertiesForEventSuccess',
                ])
                .toMatchValues({
                    eventPropertiesCacheMap: partial({
                        [eventDefinition.id]: partial({
                            count: 5,
                            results: mockEventPropertyDefinitions.slice(0, 5),
                            previous: null,
                            current: propertiesStartingUrl,
                            next: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=5&offset=5`,
                        }),
                    }),
                })

            // Check cache directly
            expect(logic.cache.apiCache).toMatchObject({
                [startingUrl]: expect.objectContaining({
                    count: 50,
                }),
                [propertiesStartingUrl]: expect.objectContaining({
                    count: 5,
                }),
                [`api/projects/${MOCK_TEAM_ID}/events?event=event1&limit=1`]: expect.objectContaining(
                    mockEvent.properties
                ),
            })

            expect(api.get).toHaveBeenCalledTimes(3)
            expect(api.get).toHaveBeenNthCalledWith(1, startingUrl)
            expect(api.get).toHaveBeenNthCalledWith(2, propertiesStartingUrl)
            expect(api.get).toHaveBeenNthCalledWith(3, `api/projects/${MOCK_TEAM_ID}/events?event=event1&limit=1`)

            await expectLogic(logic, () => {
                logic.actions.loadPropertiesForEvent(eventDefinition, startingUrl)
            }).toDispatchActions(['loadPropertiesForEvent', 'loadPropertiesForEventSuccess'])

            // Doesn't call api.get again
            expect(api.get).toHaveBeenCalledTimes(3)
        })

        it('inject example', async () => {
            await expectLogic(logic, () => {
                logic.actions.loadPropertiesForEvent({ ...eventDefinition, name: 'event_with_example' })
            })
                .toDispatchActions([
                    router.actionCreators.push(url),
                    'loadPropertiesForEvent',
                    'loadPropertiesForEventSuccess',
                ])
                .toMatchValues({
                    eventPropertiesCacheMap: partial({
                        [eventDefinition.id]: partial({
                            count: 5,
                            previous: null,
                            results: mockEventPropertyDefinitions.slice(0, 5).map((prop) => {
                                const examples: Record<string, string> = {
                                    $browser: '"Chrome"',
                                    prop1: '{"plan":"scale","seats":[1,2]}',
                                    purchase_value: `"${'x'.repeat(198)}...`,
                                }
                                return prop.name in examples ? { ...prop, example: examples[prop.name] } : prop
                            }),
                            next: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=5&offset=5`,
                        }),
                    }),
                })
        })

        it('pagination forwards and backwards', async () => {
            await expectLogic(logic, () => {
                logic.actions.loadPropertiesForEvent(eventDefinition)
            })
                .toDispatchActionsInAnyOrder([
                    router.actionCreators.push(url),
                    'loadEventDefinitions',
                    'loadEventDefinitionsSuccess',
                    'loadPropertiesForEvent',
                    'loadPropertiesForEventSuccess',
                ])
                .toMatchValues({
                    eventPropertiesCacheMap: partial({
                        [eventDefinition.id]: partial({
                            count: 5,
                            next: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=5&offset=5`,
                        }),
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(3)
            // Forwards
            await expectLogic(logic, () => {
                logic.actions.loadPropertiesForEvent(
                    eventDefinition,
                    `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=5&offset=5`
                )
            })
                .toDispatchActions(['loadPropertiesForEvent', 'loadPropertiesForEventSuccess'])
                .toMatchValues({
                    eventPropertiesCacheMap: partial({
                        [eventDefinition.id]: partial({
                            count: 3,
                            previous: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=5`,
                            next: null,
                        }),
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(4)
            // Backwards
            await expectLogic(logic, () => {
                logic.actions.loadPropertiesForEvent(eventDefinition, propertiesStartingUrl)
            })
                .toDispatchActions(['loadPropertiesForEvent', 'loadPropertiesForEventSuccess'])
                .toMatchValues({
                    eventPropertiesCacheMap: partial({
                        [eventDefinition.id]: partial({
                            count: 5,
                            next: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=5&offset=5`,
                        }),
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(4)
        })
    })
})
