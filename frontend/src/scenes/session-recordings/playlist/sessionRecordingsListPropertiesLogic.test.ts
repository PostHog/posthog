import { waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { sessionRecordingPinnedPropertiesLogic } from 'scenes/session-recordings/player/player-meta/sessionRecordingPinnedPropertiesLogic'
import { sessionRecordingsListPropertiesLogic } from 'scenes/session-recordings/playlist/sessionRecordingsListPropertiesLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { SessionRecordingType } from '~/types'

const EXPECTED_RECORDING_PROPERTIES = [
    {
        id: 's1',
        properties: {
            $browser: 'Chrome',
            $device_type: 'Desktop',
            $geoip_country_code: 'AU',
            $os: 'Windows',
            $os_name: 'Windows 10',
            $entry_referring_domain: 'google.com',
            $ip: '192.0.2.1',
        },
    },
    {
        id: 's2',
        properties: {
            $browser: 'Safari',
            $device_type: 'Mobile',
            $geoip_country_code: 'GB',
            $os: 'iOS',
            $os_name: 'iOS 14',
            $entry_referring_domain: 'google.com',
        },
    },
]

const EXPECTED_RECORDING_PROPERTIES_BY_ID = {
    s1: {
        $browser: 'Chrome',
        $device_type: 'Desktop',
        $geoip_country_code: 'AU',
        $os: 'Windows',
        $os_name: 'Windows 10',
        $entry_referring_domain: 'google.com',
        $ip: '192.0.2.1',
    },
    s2: {
        $browser: 'Safari',
        $device_type: 'Mobile',
        $geoip_country_code: 'GB',
        $os: 'iOS',
        $os_name: 'iOS 14',
        $entry_referring_domain: 'google.com',
    },
}

const mockSessons: SessionRecordingType[] = [
    {
        id: 's1',
        start_time: '2021-01-01T00:00:00Z',
        end_time: '2021-01-01T01:00:00Z',
        viewed: false,
        viewers: [],
        recording_duration: 0,
        snapshot_source: 'web',
    },
    {
        id: 's2',
        start_time: '2021-01-01T02:00:00Z',
        end_time: '2021-01-01T03:00:00Z',
        viewed: false,
        viewers: [],
        recording_duration: 0,
        snapshot_source: 'mobile',
    },

    {
        id: 's3',
        start_time: '2021-01-01T03:00:00Z',
        end_time: '2021-01-01T04:00:00Z',
        viewed: false,
        viewers: [],
        recording_duration: 0,
        snapshot_source: 'unknown',
    },
]

// matches the order of the base columns in the properties query, after the leading session_id
const S1_BASE_ROW = [
    's1',
    'AU',
    'Chrome',
    'Desktop',
    'Windows',
    'Windows 10',
    'google.com',
    null,
    null,
    null,
    '192.0.2.1',
]
const S2_BASE_ROW = ['s2', 'GB', 'Safari', 'Mobile', 'iOS', 'iOS 14', 'google.com', null, null, null, null]

// mock the query endpoint with a per-request handler that receives the HogQL query string
const useQueryMocks = (handler: (query: string) => unknown): void => {
    useMocks({
        post: {
            '/api/environments/:team_id/query/:kind': async (info: any) => {
                const body = await info.request.json()
                return handler(body.query.query)
            },
        },
    })
}

describe('sessionRecordingsListPropertiesLogic', () => {
    let logic: ReturnType<typeof sessionRecordingsListPropertiesLogic.build>

    beforeEach(() => {
        useMocks({
            post: {
                '/api/environments/:team_id/query/:kind': {
                    results: [S1_BASE_ROW, S2_BASE_ROW],
                },
            },
        })
        initKeaTests()
    })

    beforeEach(() => {
        logic = sessionRecordingsListPropertiesLogic()
        logic.mount()
        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties([])
        featureFlagLogic.actions.setFeatureFlags([], {})
    })

    it('loads properties', async () => {
        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions(mockSessons)
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        expect(logic.values).toMatchObject({
            recordingProperties: EXPECTED_RECORDING_PROPERTIES,
            recordingPropertiesById: EXPECTED_RECORDING_PROPERTIES_BY_ID,
        })
    })

    it('reads the event list from the taxonomy after it loads, not when the module loads', async () => {
        // The jest setup fills the shared taxonomy, so load a fresh copy that starts empty, as on a page load.
        await jest.isolateModulesAsync(async () => {
            const {
                buildPropertiesQuery,
            }: typeof import('./sessionRecordingsListPropertiesLogic') = require('./sessionRecordingsListPropertiesLogic')
            const {
                loadCoreFilterDefinitions,
            }: typeof import('~/taxonomy/loadCoreFilterDefinitions') = require('~/taxonomy/loadCoreFilterDefinitions')
            await loadCoreFilterDefinitions()

            const query = buildPropertiesQuery(['s1'], mockSessons[0].start_time, mockSessons[0].end_time, [])
            expect(query).toContain("'$pageview'")
            expect(query).not.toContain("'$feature_flag_called'")
        })
    })

    it('does not loads cached properties', async () => {
        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions(mockSessons)
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        expect(logic.values).toMatchObject({
            recordingPropertiesById: EXPECTED_RECORDING_PROPERTIES_BY_ID,
        })

        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions(mockSessons)
        }).toNotHaveDispatchedActions(['loadPropertiesForSessionsSuccess'])

        expect(logic.values).toMatchObject({
            recordingPropertiesById: EXPECTED_RECORDING_PROPERTIES_BY_ID,
        })
    })

    it('lets overlapping batches land without requesting an in-flight session again', async () => {
        const issuedQueries: string[] = []
        const pending: (() => void)[] = []
        useQueryMocks((query) => {
            issuedQueries.push(query)
            return new Promise((resolve) => {
                pending.push(() =>
                    resolve({ results: [S1_BASE_ROW, S2_BASE_ROW].filter((row) => query.includes(`'${row[0]}'`)) })
                )
            })
        })

        logic.actions.loadPropertiesForSessions([mockSessons[0]])
        await waitFor(() => expect(issuedQueries).toHaveLength(1))
        logic.actions.maybeLoadPropertiesForSessions(mockSessons)
        await waitFor(() => expect(issuedQueries).toHaveLength(2))
        expect(issuedQueries[1]).not.toContain("'s1'")

        await expectLogic(logic, () => {
            pending.forEach((resolve) => resolve())
        }).toDispatchActions(['loadPropertiesForSessionsSuccess', 'loadPropertiesForSessionsSuccess'])

        expect(logic.values.recordingPropertiesById).toMatchObject(EXPECTED_RECORDING_PROPERTIES_BY_ID)
    })

    it('gets a row back for every session in a batch of more than 100', async () => {
        const sessions = Array.from({ length: 101 }, (_, index) => ({ ...mockSessons[0], id: `batch-${index}` }))
        // the query endpoint returns 100 rows unless the query sets its own LIMIT
        useQueryMocks((query) => {
            const ids = [...query.matchAll(/'(batch-\d+)'/g)].map((match) => match[1])
            const limit = Number(/\bLIMIT\s+(\d+)/.exec(query)?.[1] ?? 100)
            return { results: ids.slice(0, limit).map((id) => [id, ...S1_BASE_ROW.slice(1)]) }
        })

        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions(sessions)
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        expect(Object.keys(logic.values.recordingPropertiesById)).toHaveLength(101)
    })

    it.each([
        ['absent', undefined, false],
        ['off', false, false],
        ['in control', 'control', true],
        ['in the chip arm', 'player_chip', true],
    ])(
        'reads the entry medium only while the replay placement experiment is %s',
        async (_, placement: string | boolean | undefined, readsMedium: boolean) => {
            featureFlagLogic.actions.setFeatureFlags(
                [],
                placement === undefined ? {} : { [FEATURE_FLAGS.XPM_REPLAY_PLACEMENT]: placement }
            )
            const issuedQueries: string[] = []
            useQueryMocks((query) => {
                issuedQueries.push(query)
                return { results: [readsMedium ? [...S1_BASE_ROW, 'Email'] : S1_BASE_ROW] }
            })

            await expectLogic(logic, () => {
                logic.actions.loadPropertiesForSessions([mockSessons[0]])
            }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

            const selectList = issuedQueries[0].split('FROM events')[0]
            expect(selectList.includes('any(session.$entry_utm_medium) as $entry_utm_medium')).toBe(readsMedium)
            expect(logic.values.recordingPropertiesById['s1']?.['$entry_utm_medium']).toBe(
                readsMedium ? 'Email' : undefined
            )
        }
    )

    it('reads the entry medium for loaded sessions once the placement flag resolves, whichever load lands last', async () => {
        const issuedQueries: string[] = []
        const pending: (() => void)[] = []
        useQueryMocks((query) => {
            issuedQueries.push(query)
            const row = query.includes('$entry_utm_medium') ? [...S1_BASE_ROW, 'email'] : S1_BASE_ROW
            return new Promise((resolve) => pending.push(() => resolve({ results: [row] })))
        })

        logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        await waitFor(() => expect(issuedQueries).toHaveLength(1))
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.XPM_REPLAY_PLACEMENT]: 'player_chip' })
        await waitFor(() => expect(issuedQueries).toHaveLength(2))

        await expectLogic(logic, () => pending[1]()).toDispatchActions(['loadPropertiesForSessionsSuccess'])
        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({ $entry_utm_medium: 'email' })

        await expectLogic(logic, () => pending[0]()).toDispatchActions(['loadPropertiesForSessionsSuccess'])
        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({
            $browser: 'Chrome',
            $entry_utm_medium: 'email',
        })
    })

    it('reads the entry medium for loaded sessions when the next page loads inside the debounce window', async () => {
        useQueryMocks((query) => {
            const rows = [S1_BASE_ROW, S2_BASE_ROW].filter((row) => query.includes(`'${row[0]}'`))
            return { results: query.includes('$entry_utm_medium') ? rows.map((row) => [...row, 'email']) : rows }
        })
        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        await expectLogic(logic, () => {
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.XPM_REPLAY_PLACEMENT]: 'player_chip' })
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[1]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({ $entry_utm_medium: 'email' })
        expect(logic.values.recordingPropertiesById['s2']).toMatchObject({ $entry_utm_medium: 'email' })
    })

    it('reads the replay placement experiment without counting the viewer as exposed', async () => {
        // A page reports a flag's exposure once, so load fresh modules that have reported nothing yet.
        await jest.isolateModulesAsync(async () => {
            const isolatedPosthog: typeof posthog = require('posthog-js').default
            const { initKeaTests: initIsolatedKea }: typeof import('~/test/init') = require('~/test/init')
            const {
                featureFlagLogic: isolatedFlags,
            }: typeof import('lib/logic/featureFlagLogic') = require('lib/logic/featureFlagLogic')
            const {
                sessionRecordingsListPropertiesLogic: isolatedLogic,
            }: typeof import('./sessionRecordingsListPropertiesLogic') = require('./sessionRecordingsListPropertiesLogic')
            initIsolatedKea()
            const captureSpy = jest.spyOn(isolatedPosthog, 'capture')
            isolatedFlags.mount()
            isolatedFlags.actions.setFeatureFlags([], { [FEATURE_FLAGS.XPM_REPLAY_PLACEMENT]: 'player_chip' })
            const listLogic = isolatedLogic()
            listLogic.mount()

            expect(listLogic.values.extraSessionProperties).toEqual(['$entry_utm_medium'])
            expect(captureSpy).not.toHaveBeenCalledWith('$feature_flag_called', expect.anything())
        })
    })

    it('fetches pinned session properties alongside the base properties', async () => {
        const issuedQueries: string[] = []
        useQueryMocks((query) => {
            issuedQueries.push(query)
            return { results: [[...S1_BASE_ROW, 'paid', 'Paid Search']] }
        })

        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties([
            'Start',
            'email',
            '$entry_utm_medium',
            '$channel_type',
        ])

        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        expect(issuedQueries).toHaveLength(1)
        // The WHERE clause lists the core event names, so a pin can only be found absent by looking
        // at the select list. Searching the whole query trips over an unrelated event that shares the
        // pin's name as a substring.
        const selectList = issuedQueries[0].split('FROM events')[0]
        expect(selectList).toContain('any(session.$entry_utm_medium) as $entry_utm_medium')
        expect(selectList).toContain('any(session.$channel_type) as $channel_type')
        // non-session pins must not leak into the query
        expect(selectList).not.toContain('email')
        expect(selectList).not.toContain('Start')

        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({
            $browser: 'Chrome',
            $entry_utm_medium: 'paid',
            $channel_type: 'Paid Search',
        })
    })

    it('refetches cached sessions that are missing newly pinned session properties', async () => {
        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions(mockSessons)
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        useQueryMocks(() => ({ results: [[...S1_BASE_ROW, 'paid']] }))
        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$entry_utm_medium'])

        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({ $entry_utm_medium: 'paid' })

        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        }).toNotHaveDispatchedActions(['loadPropertiesForSessions'])
    })

    it('falls back to the base properties when a pinned session property fails to query', async () => {
        const issuedQueries: string[] = []
        useQueryMocks((query) => {
            issuedQueries.push(query)
            if (query.includes('$entry_utm_medium')) {
                return [400, { detail: 'unknown field' }]
            }
            return {
                results: [query.includes('$channel_type') ? [...S1_BASE_ROW, 'Paid Search'] : S1_BASE_ROW],
            }
        })

        // a queryable pin loads fine on its own
        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$channel_type'])
        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])
        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({ $channel_type: 'Paid Search' })

        // adding an unqueryable pin fails the wide query and falls back to the base one
        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$channel_type', '$entry_utm_medium'])
        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        // cached values survive the fallback, the failed pin stays unread, and the remembered pin set stops a refetch loop
        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({
            $browser: 'Chrome',
            $channel_type: 'Paid Search',
        })
        expect(logic.values.recordingPropertiesById['s1']).not.toHaveProperty('$entry_utm_medium')
        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        }).toNotHaveDispatchedActions(['loadPropertiesForSessions'])

        // the failed pin set is remembered: new sessions load with a single base query
        const queriesSoFar = issuedQueries.length
        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[1]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])
        expect(issuedQueries).toHaveLength(queriesSoFar + 1)
        expect(issuedQueries[issuedQueries.length - 1]).not.toContain('$entry_utm_medium')
    })

    it('asks again for a pinned property a failed query left unread once the failing pin is dropped', async () => {
        useQueryMocks((query) => {
            if (query.includes('$entry_utm_medium')) {
                return [400, { detail: 'unknown field' }]
            }
            return { results: [query.includes('$channel_type') ? [...S1_BASE_ROW, 'Paid Search'] : S1_BASE_ROW] }
        })
        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$channel_type', '$entry_utm_medium'])
        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$channel_type'])
        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])
        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({ $channel_type: 'Paid Search' })
    })

    it('reads the entry medium for experiment viewers when a pinned property fails to query', async () => {
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.XPM_REPLAY_PLACEMENT]: 'player_chip' })
        const issuedQueries: string[] = []
        useQueryMocks((query) => {
            issuedQueries.push(query)
            if (query.includes('$channel_type')) {
                return [400, { detail: 'unknown field' }]
            }
            const row = query.includes("'s2'") ? S2_BASE_ROW : S1_BASE_ROW
            return { results: [query.includes('$entry_utm_medium') ? [...row, 'email'] : row] }
        })
        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$channel_type'])

        for (const session of mockSessons.slice(0, 2)) {
            await expectLogic(logic, () => {
                logic.actions.maybeLoadPropertiesForSessions([session])
            }).toDispatchActions(['loadPropertiesForSessionsSuccess'])
            expect(logic.values.recordingPropertiesById[session.id]).toMatchObject({ $entry_utm_medium: 'email' })
        }
        const secondSessionQueries = issuedQueries.filter((query) => query.includes("'s2'"))
        expect(secondSessionQueries).toHaveLength(1)
        expect(secondSessionQueries[0].split('FROM events')[0]).not.toContain('$channel_type')
    })

    it('retries the extended query after a transient failure', async () => {
        const issuedQueries: string[] = []
        let failWideQuery = true
        useQueryMocks((query) => {
            issuedQueries.push(query)
            if (query.includes('$entry_utm_medium')) {
                if (failWideQuery) {
                    return [500, { detail: 'timeout' }]
                }
                return { results: [[...(query.includes("'s1'") ? S1_BASE_ROW : S2_BASE_ROW), 'Paid Search', 'paid']] }
            }
            if (query.includes('$channel_type')) {
                return { results: [[...S1_BASE_ROW, 'Paid Search']] }
            }
            return { results: [S1_BASE_ROW] }
        })
        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$channel_type'])
        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$channel_type', '$entry_utm_medium'])
        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({ $channel_type: 'Paid Search' })
        expect(logic.values.recordingPropertiesById['s1']).not.toHaveProperty('$entry_utm_medium')

        // a 5xx does not mark the pin set unqueryable — the next batch retries the wide query
        failWideQuery = false
        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[1]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])

        expect(issuedQueries[issuedQueries.length - 1]).toContain('$entry_utm_medium')
        expect(logic.values.recordingPropertiesById['s2']).toMatchObject({ $entry_utm_medium: 'paid' })

        await expectLogic(logic, () => {
            logic.actions.maybeLoadPropertiesForSessions([mockSessons[0]])
        }).toDispatchActions(['loadPropertiesForSessionsSuccess'])
        expect(logic.values.recordingPropertiesById['s1']).toMatchObject({ $entry_utm_medium: 'paid' })
    })

    it('resolves instead of throwing when the base query fails with no pins to fall back on', async () => {
        useQueryMocks(() => [500, { detail: 'ClickHouse is unavailable' }])

        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions(mockSessons)
        })
            .toDispatchActions(['loadPropertiesForSessionsSuccess'])
            .toNotHaveDispatchedActions(['loadPropertiesForSessionsFailure'])

        expect(logic.values.recordingPropertiesById).toEqual({})
    })

    it('resolves instead of throwing when both the wide and fallback queries fail', async () => {
        useQueryMocks(() => [500, { detail: 'ClickHouse is unavailable' }])
        sessionRecordingPinnedPropertiesLogic.actions.setPinnedProperties(['$entry_utm_medium'])

        await expectLogic(logic, () => {
            logic.actions.loadPropertiesForSessions(mockSessons)
        })
            .toDispatchActions(['loadPropertiesForSessionsSuccess'])
            .toNotHaveDispatchedActions(['loadPropertiesForSessionsFailure'])

        // an outage on both queries isn't a 400, so the pin set isn't blacklisted (it's retried next batch)
        expect(logic.values.unqueryableExtraProperties).toBeNull()
    })
})
