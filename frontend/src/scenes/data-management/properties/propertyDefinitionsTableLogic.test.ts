import { MOCK_GROUP_TYPES, MOCK_TEAM_ID, api } from 'lib/api.mock'

import { combineUrl, router } from 'kea-router'
import { expectLogic, partial } from 'kea-test-utils'
import posthog from 'posthog-js'

import { EVENT_PROPERTY_DEFINITIONS_PER_PAGE, FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { propertyDefinitionsTableLogic } from 'scenes/data-management/properties/propertyDefinitionsTableLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { mockEventPropertyDefinitions } from '~/test/mocks'

describe('propertyDefinitionsTableLogic', () => {
    let logic: ReturnType<typeof propertyDefinitionsTableLogic.build>

    beforeEach(async () => {
        useMocks({
            get: {
                '/api/projects/:team/property_definitions/': ({ request }) => {
                    const url = new URL(request.url)
                    if (url.searchParams.get('limit') === '50' && !url.searchParams.get('offset')) {
                        return [
                            200,
                            {
                                results: mockEventPropertyDefinitions.slice(0, 50),
                                count: 50,
                                previous: null,
                                next: `api/projects/${MOCK_TEAM_ID}/property_definitions${
                                    combineUrl(url.pathname, {
                                        ...url.searchParams,
                                        limit: 50,
                                        offset: 50,
                                    }).search
                                }`,
                            },
                        ]
                    }
                    if (url.searchParams.get('limit') === '50' && url.searchParams.get('offset') === '50') {
                        return [
                            200,
                            {
                                results: mockEventPropertyDefinitions.slice(50, 56),
                                count: 6,
                                previous: `api/projects/${MOCK_TEAM_ID}/property_definitions${
                                    combineUrl(url.pathname, {
                                        ...url.searchParams,
                                        limit: 50,
                                        offset: undefined,
                                    }).search
                                }`,
                                next: null,
                            },
                        ]
                    }
                },
                'api/projects/:team/groups_types': MOCK_GROUP_TYPES,
            },
        })
        initKeaTests()
        await expectLogic(organizationLogic)
            .toFinishAllListeners()
            .toDispatchActions(['loadCurrentOrganizationSuccess'])
        jest.spyOn(api, 'get')
        api.get.mockClear()
        logic = propertyDefinitionsTableLogic({
            key: '1',
            syncWithUrl: true,
        })
        logic.mount()
    })

    describe('request timing', () => {
        const listRequests = (): unknown[][] =>
            api.get.mock.calls.filter(([url]) => String(url).includes('/property_definitions'))

        beforeEach(() => {
            logic.unmount()
            jest.useFakeTimers()
            api.get.mockClear()
        })

        afterEach(() => {
            jest.useRealTimers()
            featureFlagLogic.actions.setFeatureFlags([], {})
        })

        it.each([
            [false, {}],
            [true, { [FEATURE_FLAGS.DEFINITION_USAGE_SECTION]: true }],
        ])('sorts by query usage from the URL only behind its flag (%s)', async (expected, flags) => {
            featureFlagLogic.actions.setFeatureFlags(Object.keys(flags), flags)
            router.actions.push(urls.propertyDefinitions(), { ordering: '-query_usage' })
            logic = propertyDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()
            await jest.advanceTimersByTimeAsync(0)

            const requestUrls = listRequests().map(([url]) => String(url))
            expect(requestUrls).toHaveLength(1)
            expect(requestUrls[0].includes('ordering=-query_usage')).toBe(expected)
            expect(requestUrls[0].includes('include=query_usage')).toBe(expected)
        })

        it('clears the usage sort when going back to a URL without one', async () => {
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.DEFINITION_USAGE_SECTION], {
                [FEATURE_FLAGS.DEFINITION_USAGE_SECTION]: true,
            })
            router.actions.push(urls.propertyDefinitions())
            logic = propertyDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()
            await jest.advanceTimersByTimeAsync(0)
            router.actions.push(urls.propertyDefinitions(), { ordering: '-query_usage' })
            await jest.advanceTimersByTimeAsync(0)
            expect(logic.values.filters.ordering).toBe('-query_usage')

            router.actions.push(urls.propertyDefinitions())
            await jest.advanceTimersByTimeAsync(0)

            expect(logic.values.filters.ordering).toBeUndefined()
        })

        it('loads the list again with query usage when the flag turns on after the first request', async () => {
            router.actions.push(urls.propertyDefinitions())
            logic = propertyDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()
            await expectLogic(logic)
                .toDispatchActions(['loadPropertyDefinitionsSuccess'])
                .toMatchValues({ queryUsageRequested: false })

            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.DEFINITION_USAGE_SECTION], {
                [FEATURE_FLAGS.DEFINITION_USAGE_SECTION]: true,
            })

            await expectLogic(logic)
                .toDispatchActions(['loadPropertyDefinitionsSuccess'])
                .toMatchValues({ queryUsageRequested: true })
            expect(listRequests().map(([url]) => String(url).includes('include=query_usage'))).toEqual([false, true])
        })

        it.each([
            ['a comma-separated list', 'billing,web'],
            ['a JSON list', '["billing","web"]'],
        ])('reads tags from %s in the URL, and clears them when going back', async (_, tags) => {
            router.actions.push(urls.propertyDefinitions(), { tags })
            logic = propertyDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()
            await jest.advanceTimersByTimeAsync(0)
            expect(logic.values.filters.tags).toEqual(['billing', 'web'])

            router.actions.push(urls.propertyDefinitions())
            await jest.advanceTimersByTimeAsync(0)

            expect(logic.values.filters.tags).toBeUndefined()
        })

        it('sends the tag filter as a JSON list', async () => {
            router.actions.push(urls.propertyDefinitions())
            logic = propertyDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()
            await jest.advanceTimersByTimeAsync(1000)
            api.get.mockClear()

            logic.actions.setFilters({ tags: ['billing'] }, false)
            await jest.advanceTimersByTimeAsync(0)

            expect(listRequests()).toEqual([[expect.stringContaining(`tags=${encodeURIComponent('["billing"]')}`)]])
        })

        it.each<[string, Record<string, string>]>([
            ['a bare URL', {}],
            ['a search in the URL', { property: 'checkout' }],
        ])('sends one request at once when the page opens on %s', async (_, searchParams) => {
            router.actions.push(urls.propertyDefinitions(), searchParams)
            logic = propertyDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()

            expect(listRequests()).toHaveLength(1)

            await jest.advanceTimersByTimeAsync(1000)
            expect(listRequests()).toHaveLength(1)
        })

        it.each([
            ['the list has results', false],
            ['the list is empty', true],
        ])('waits for typing in the search box to pause, then sends one request when %s', async (_, emptyList) => {
            router.actions.push(urls.propertyDefinitions())
            logic = propertyDefinitionsTableLogic({ key: '1', syncWithUrl: true })
            logic.mount()
            await jest.advanceTimersByTimeAsync(1000)
            if (emptyList) {
                logic.actions.loadPropertyDefinitionsSuccess({ count: 0, results: [] })
            }
            api.get.mockClear()

            logic.actions.setFilters({ property: 'chec' })
            logic.actions.setFilters({ property: 'checkout' })
            await jest.advanceTimersByTimeAsync(500 - 1)
            expect(listRequests()).toHaveLength(0)

            await jest.advanceTimersByTimeAsync(1)
            expect(listRequests()).toEqual([[expect.stringContaining('search=checkout')]])
        })
    })

    describe('property definitions', () => {
        const startingUrl = `api/projects/${MOCK_TEAM_ID}/property_definitions${
            combineUrl('', {
                limit: EVENT_PROPERTY_DEFINITIONS_PER_PAGE,
            }).search
        }`

        it('load event definitions on navigate and cache', async () => {
            const url = urls.propertyDefinitions()
            router.actions.push(url)
            await expectLogic(logic)
                .toDispatchActions([
                    router.actionCreators.push(url),
                    'loadPropertyDefinitions',
                    'loadPropertyDefinitionsSuccess',
                ])
                .toMatchValues({
                    propertyDefinitions: partial({
                        count: 50,
                        results: mockEventPropertyDefinitions.slice(0, 50),
                        previous: null,
                        next: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=50&offset=50`,
                    }),
                })

            expect(api.get).toHaveBeenCalledTimes(1)
            expect(api.get).toHaveBeenCalledWith(startingUrl)

            await expectLogic(logic, () => {
                logic.actions.loadPropertyDefinitions(startingUrl)
            }).toDispatchActions(['loadPropertyDefinitions', 'loadPropertyDefinitionsSuccess'])

            // Doesn't call api.get again
            expect(api.get).toHaveBeenCalledTimes(1)
        })

        it.each([
            {
                outcome: 'succeeded',
                error: null,
                action: 'loadPropertyDefinitionsSuccess',
                event: 'event property definitions page load succeeded',
                expectedProperties: { num_results: 50 },
            },
            {
                outcome: 'failed',
                error: 'request failed',
                action: 'loadPropertyDefinitionsFailure',
                event: 'event property definitions page load failed',
                expectedProperties: { error: 'There was an unknown error fetching property definitions.' },
            },
        ])(
            'captures when loading property definitions $outcome',
            async ({ error, action, event, expectedProperties }) => {
                const capture = jest.spyOn(posthog, 'capture').mockImplementation()
                try {
                    if (error) {
                        api.get.mockRejectedValueOnce(error)
                    }
                    await expectLogic(logic, () =>
                        logic.actions.loadPropertyDefinitions(startingUrl)
                    ).toDispatchActions([action])

                    expect(capture).toHaveBeenCalledWith(
                        event,
                        expect.objectContaining({ load_time: expect.any(Number), ...expectedProperties })
                    )
                } finally {
                    capture.mockRestore()
                }
            }
        )

        it('pagination forwards and backwards', async () => {
            const url = urls.propertyDefinitions()
            router.actions.push(url)
            await expectLogic(logic)
                .toDispatchActions([
                    router.actionCreators.push(url),
                    'loadPropertyDefinitions',
                    'loadPropertyDefinitionsSuccess',
                ])
                .toMatchValues({
                    propertyDefinitions: partial({
                        count: 50,
                        next: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=50&offset=50`,
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(1)
            // Forwards
            await expectLogic(logic, () => {
                logic.actions.loadPropertyDefinitions(
                    `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=50&offset=50`
                )
            })
                .toDispatchActions(['loadPropertyDefinitions', 'loadPropertyDefinitionsSuccess'])
                .toFinishAllListeners()
                .toMatchValues({
                    propertyDefinitions: partial({
                        count: 6,
                        previous: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=50`,
                        next: null,
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(2)
            // Backwards
            await expectLogic(logic, () => {
                logic.actions.loadPropertyDefinitions(startingUrl)
            })
                .toDispatchActions(['loadPropertyDefinitions', 'loadPropertyDefinitionsSuccess'])
                .toMatchValues({
                    propertyDefinitions: partial({
                        count: 50,
                        next: `api/projects/${MOCK_TEAM_ID}/property_definitions?limit=50&offset=50`,
                    }),
                })
            expect(api.get).toHaveBeenCalledTimes(2)
        })
    })
})
