import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { sceneLogic } from 'scenes/sceneLogic'
import { Scene } from 'scenes/sceneTypes'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { RealtimeCohortsJoinStateEnumApi } from 'products/cohorts/frontend/generated/api.schemas'
import { realtimeCohortsJoinLogic } from 'products/cohorts/frontend/realtime/realtimeCohortsJoinLogic'

import { cohortsSceneLogic } from './cohortsSceneLogic'

const MOCK_COHORTS = {
    count: 2,
    results: [
        {
            id: 1,
            name: 'Cohort one',
            count: 1,
            groups: [],
            filters: {
                properties: {
                    type: 'AND',
                    values: [],
                },
            },
            is_calculating: false,
            is_static: false,
            created_at: '2023-08-01T00:00:00Z',
        },
        {
            id: 2,
            name: 'Cohort two',
            count: 2,
            groups: [],
            filters: {
                properties: {
                    type: 'AND',
                    values: [],
                },
            },
            is_calculating: true,
            is_static: false,
            created_at: '2023-08-02T00:00:00Z',
        },
    ],
}
const REFUSAL_DETAIL = "Real-time can't be turned on for cohort 'Realtime off', because it is a static cohort."
const TURNED_ON = "Real-time is on for 'Realtime off'. PostHog is preparing it, so feature flags can't target it yet."
const PREPARING = { realtime: { state: 'building' } }
const blankScene = (): any => ({ scene: { component: () => null, logic: null } })
const scenes: any = { [Scene.Dashboards]: blankScene }

describe('cohortsSceneLogic', () => {
    let logic: ReturnType<typeof cohortsSceneLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team/cohorts/': MOCK_COHORTS,
            },
            delete: {
                '/api/projects/:team/cohorts/:id/': { success: true },
            },
            patch: {
                '/api/projects/:team/cohorts/:id/': async ({ request }) => {
                    const data = (await request.json()) as Record<string, any>
                    return { ...MOCK_COHORTS.results[0], ...data }
                },
            },
        })
        initKeaTests()
        sceneLogic({ scenes }).mount()
        logic = cohortsSceneLogic()
        logic.mount()
    })

    describe('cohortsSceneLogic', () => {
        describe('core assumptions', () => {
            it('sets polling timeout for calculating cohorts when on cohorts page', async () => {
                // Set the current location to the cohorts page
                router.actions.push(urls.cohorts())

                await expectLogic(logic).toDispatchActions(['loadCohorts', 'loadCohortsSuccess'])
                // Check that the polling timeout disposable was registered
                expect(logic.cache.disposables.registry.has('pollTimeout')).toBe(true)
            })
        })

        describe('cohort filters', () => {
            it('can set and update filters', async () => {
                // Navigate to cohorts page first
                router.actions.push(urls.cohorts())

                // Wait for initial load
                await expectLogic(logic).toDispatchActions(['loadCohortsSuccess'])

                // Test search filter
                await expectLogic(logic, () => {
                    logic.actions.setCohortFilters({ search: 'test' })
                })
                    .toDispatchActions(['setCohortFilters', 'loadCohorts', 'loadCohortsSuccess'])
                    .toMatchValues({
                        cohortFilters: expect.objectContaining({ search: 'test' }),
                    })

                // Test pagination
                await expectLogic(logic, () => {
                    logic.actions.setCohortFilters({ page: 2 })
                })
                    .toDispatchActions(['setCohortFilters', 'loadCohorts', 'loadCohortsSuccess'])
                    .toMatchValues({
                        cohortFilters: expect.objectContaining({ page: 2 }),
                    })

                // Test type filter
                await expectLogic(logic, () => {
                    logic.actions.setCohortFilters({ type: 'static' })
                })
                    .toDispatchActions(['setCohortFilters', 'loadCohorts', 'loadCohortsSuccess'])
                    .toMatchValues({
                        cohortFilters: expect.objectContaining({ type: 'static' }),
                    })

                // Test created_by_id filter
                await expectLogic(logic, () => {
                    logic.actions.setCohortFilters({ created_by_id: 123 })
                })
                    .toDispatchActions(['setCohortFilters', 'loadCohorts', 'loadCohortsSuccess'])
                    .toMatchValues({
                        cohortFilters: expect.objectContaining({ created_by_id: 123 }),
                    })
            })
        })

        describe('request timing', () => {
            let listCohorts: jest.SpyInstance

            beforeEach(() => {
                logic.unmount()
                jest.useFakeTimers()
                listCohorts = jest.spyOn(api.cohorts, 'listPaginated').mockResolvedValue({ count: 0, results: [] })
            })

            afterEach(() => {
                listCohorts.mockRestore()
                jest.useRealTimers()
            })

            it.each<[string, Record<string, string>]>([
                ['a bare URL', {}],
                ['a search in the URL', { search: 'paying' }],
            ])('sends one request at once when the page opens on %s', async (_, searchParams) => {
                router.actions.push(urls.cohorts(), searchParams)
                logic = cohortsSceneLogic()
                logic.mount()

                expect(listCohorts).toHaveBeenCalledTimes(1)

                await jest.advanceTimersByTimeAsync(1000)
                expect(listCohorts).toHaveBeenCalledTimes(1)
            })

            it('waits for typing in the search box to pause, then sends one request', async () => {
                router.actions.push(urls.cohorts())
                logic = cohortsSceneLogic()
                logic.mount()
                await jest.advanceTimersByTimeAsync(1000)
                listCohorts.mockClear()

                logic.actions.setCohortFilters({ search: 'pay', page: 1 })
                logic.actions.setCohortFilters({ search: 'paying', page: 1 })
                await jest.advanceTimersByTimeAsync(299)
                expect(listCohorts).not.toHaveBeenCalled()

                await jest.advanceTimersByTimeAsync(1)
                expect(listCohorts).toHaveBeenCalledTimes(1)
                expect(listCohorts).toHaveBeenCalledWith(expect.objectContaining({ search: 'paying' }))
            })

            it.each<[RealtimeCohortsJoinStateEnumApi, number]>([
                ['serving', 1],
                ['setting_up', 0],
            ])('when the project join reaches %s, sends %s extra list request(s)', async (joinState, extraRequests) => {
                router.actions.push(urls.cohorts())
                logic = cohortsSceneLogic()
                logic.mount()
                await jest.advanceTimersByTimeAsync(0)
                listCohorts.mockClear()

                realtimeCohortsJoinLogic.actions.setJoinState(joinState)

                expect(listCohorts).toHaveBeenCalledTimes(extraRequests)
            })

            it.each<[string, [number, Record<string, any>], boolean, string | null, string | null, boolean?]>([
                [
                    'the server starts preparing it',
                    [200, PREPARING],
                    true,
                    `${TURNED_ON} We'll notify you when it's ready.`,
                    null,
                ],
                [
                    'the server starts preparing it, on an instance that sends email',
                    [200, PREPARING],
                    true,
                    `${TURNED_ON} We'll notify you in PostHog and by email when it's ready.`,
                    null,
                    true,
                ],
                ['the server starts preparing it, with notifications off', [200, PREPARING], false, TURNED_ON, null],
                ['the server turns realtime on', [200, {}], true, TURNED_ON, null],
                ['the server refuses', [400, { detail: REFUSAL_DETAIL }], true, null, REFUSAL_DETAIL],
            ])(
                'after a turn-on from a row where %s, tells the user and reloads the list and the team once',
                async (_, [status, body], notifications, shownSuccess, shownError, emailServiceAvailable = false) => {
                    let requestBody: unknown = null
                    useMocks({
                        post: {
                            '/api/projects/:team/cohorts/3/realtime/': async ({ request }) => {
                                requestBody = await request.json()
                                return [status, body]
                            },
                        },
                    })
                    const toastError = jest.spyOn(lemonToast, 'error')
                    const toastSuccess = jest.spyOn(lemonToast, 'success')
                    featureFlagLogic.actions.setFeatureFlags([], {
                        [FEATURE_FLAGS.REAL_TIME_NOTIFICATIONS]: notifications,
                    })
                    router.actions.push(urls.cohorts())
                    logic = cohortsSceneLogic()
                    logic.mount()
                    await jest.advanceTimersByTimeAsync(0)
                    listCohorts.mockClear()
                    preflightLogic.actions.loadPreflightSuccess({
                        ...preflightLogic.values.preflight,
                        email_service_available: emailServiceAvailable,
                    } as any)

                    logic.actions.turnOnRealtime(3, 'Realtime off')
                    expect(logic.values.cohortIdsTurningOnRealtime).toEqual([3])
                    await jest.advanceTimersByTimeAsync(0)

                    expect(requestBody).toEqual({ enabled: true })
                    if (shownError) {
                        expect(toastError).toHaveBeenCalledWith(shownError, {
                            capturedMessage: expect.not.stringContaining('Realtime off'),
                        })
                    } else {
                        expect(toastError).not.toHaveBeenCalled()
                    }
                    expect(toastSuccess.mock.calls).toEqual(shownSuccess ? [[shownSuccess]] : [])
                    expect(logic.values.cohortIdsTurningOnRealtime).toEqual([])
                    expect(listCohorts).toHaveBeenCalledTimes(1)
                    await expectLogic(teamLogic).toDispatchActions(['refreshCurrentTeam'])
                    toastError.mockRestore()
                    toastSuccess.mockRestore()
                }
            )
        })

        describe('cohort operations', () => {
            it('can delete a cohort', async () => {
                // Wait for initial load
                await expectLogic(logic).toDispatchActions(['loadCohortsSuccess'])

                jest.spyOn(api.cohorts, 'determineDeleteEndpoint').mockImplementation(() => 'cohorts')

                await expectLogic(logic, () => {
                    logic.actions.deleteCohort({ id: 1 })
                })
                    .toDispatchActions(['deleteCohort'])
                    .toMatchValues({
                        cohorts: expect.objectContaining({
                            results: expect.not.arrayContaining([
                                expect.objectContaining({
                                    id: 1,
                                }),
                            ]),
                        }),
                    })
            })

            it('puts the cohort back when the server refuses the delete', async () => {
                await expectLogic(logic).toDispatchActions(['loadCohortsSuccess'])
                useMocks({
                    patch: {
                        '/api/projects/:team/cohorts/:id': () => [
                            400,
                            { detail: 'This cohort is used in 1 active feature flag(s).' },
                        ],
                    },
                })

                await expectLogic(logic, () => {
                    logic.actions.deleteCohort({ id: 1 })
                })
                    .toDispatchActions(['deleteCohort', 'loadCohortsSuccess'])
                    .toMatchValues({
                        cohorts: expect.objectContaining({
                            results: expect.arrayContaining([expect.objectContaining({ id: 1 })]),
                        }),
                    })
            })
        })

        describe('selectors', () => {
            it('correctly calculates pagination values', async () => {
                router.actions.push(urls.cohorts())
                // Wait for the initial load
                await expectLogic(logic).toDispatchActions(['loadCohortsSuccess'])

                await expectLogic(logic).toMatchValues({
                    pagination: expect.objectContaining({
                        currentPage: 1,
                        pageSize: 100,
                        entryCount: 2,
                    }),
                })
            })

            it('calculates shouldShowEmptyState correctly', async () => {
                router.actions.push(urls.cohorts())

                // With cohorts loaded, should not show empty state
                await expectLogic(logic).toDispatchActions(['loadCohortsSuccess'])
                expect(logic.values.shouldShowEmptyState).toBe(false)

                // With no cohorts and default filters, should show empty state
                logic.actions.loadCohortsSuccess({ count: 0, results: [] })
                expect(logic.values.shouldShowEmptyState).toBe(true)

                // With no cohorts but with search filter, should not show empty state
                logic.actions.setCohortFilters({ search: 'test' })
                expect(logic.values.shouldShowEmptyState).toBe(false)
            })
        })

        describe('load errors', () => {
            it.each([
                ['detail from the error object', { detail: 'Unknown table `person`' }, 'Unknown table `person`'],
                ['the error string when there is no detail', {}, 'Internal server error'],
                ['the default message when detail is undefined', { detail: undefined }, 'Error loading cohorts'],
            ])('tracks %s', async (_, errorObject, expected) => {
                router.actions.push(urls.cohorts())
                await expectLogic(logic).toDispatchActions(['loadCohortsSuccess'])
                expect(logic.values.cohortsLoadError).toBe(null)

                logic.actions.loadCohortsFailure('Internal server error', errorObject)
                expect(logic.values.cohortsLoadError).toBe(expected)
            })

            it('suppresses the empty state while there is a load error', async () => {
                router.actions.push(urls.cohorts())
                await expectLogic(logic).toDispatchActions(['loadCohortsSuccess'])

                logic.actions.loadCohortsFailure('Internal server error', { detail: 'Unknown table `person`' })
                expect(logic.values.shouldShowEmptyState).toBe(false)
            })

            it('clears the error when retrying the load', async () => {
                router.actions.push(urls.cohorts())
                await expectLogic(logic).toDispatchActions(['loadCohortsSuccess'])

                logic.actions.loadCohortsFailure('Internal server error', { detail: 'Unknown table `person`' })
                expect(logic.values.cohortsLoadError).toBe('Unknown table `person`')

                logic.actions.loadCohorts()
                expect(logic.values.cohortsLoadError).toBe(null)
            })
        })
    })
})
