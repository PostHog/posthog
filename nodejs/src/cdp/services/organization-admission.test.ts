import { register } from 'prom-client'
import { clearTimeout as realClearTimeout, setTimeout as realSetTimeout } from 'timers'

import { defaultConfig } from '~/common/config/config'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { createTestTeamFixture } from '~/tests/helpers/sql'

import { Hub, Team } from '../../types'
import { startPostgresProxy } from '../_tests/postgres-proxy'
import {
    OrganizationAdmission,
    SNAPSHOT_MAX_AGE_MS,
    createOrganizationAdmission,
    parseLookupTimeoutMs,
} from './organization-admission'

describe('OrganizationAdmission', () => {
    let hub: Hub

    const deactivatedWorkCount = async (): Promise<number> => {
        const values = (await register.getSingleMetric('cdp_deactivated_organization_work_total')?.get())?.values
        return values?.find((v) => v.labels.stage === 'hog_function_dispatch')?.value ?? 0
    }

    beforeEach(async () => {
        hub = await createHub()
    })

    afterEach(async () => {
        jest.useRealTimers()
        jest.restoreAllMocks()
        await closeHub(hub)
    })

    it.each([0, -1_000, 5, 99, 1.5, 60_001, Number.NaN])('refuses a lookup timeout of %s', (lookupTimeoutMs) => {
        expect(() => createOrganizationAdmission('shadow', hub.postgres, lookupTimeoutMs)).toThrow(
            'CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS must be a whole number from 100 to 60000'
        )
    })

    it.each(['200ms', 'garbage', '5_000', '', '1e3', '-5000'])(
        'refuses the env value "%s" for the lookup timeout',
        (value) => {
            expect(() => parseLookupTimeoutMs(value)).toThrow(
                'CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS must be a whole number from 100 to 60000'
            )
        }
    )

    it('reads a whole number env value as the lookup timeout', () => {
        expect(parseLookupTimeoutMs(' 5000 ')).toEqual(5000)
    })

    it('opens no database connection in off mode', async () => {
        const { team } = await createTestTeamFixture(hub.postgres)
        const proxy = await startPostgresProxy(hub.DATABASE_URL)
        const router = new PostgresRouter({ DATABASE_URL: proxy.url, POSTGRES_CONNECTION_POOL_SIZE: 1 })
        try {
            const admission = createOrganizationAdmission('off', router)
            admission.count([team.id], (teamId) => teamId, 'hog_function_dispatch')
            await admission.settled()
        } finally {
            await router.end()
            await proxy.close()
        }

        expect(proxy.connections()).toEqual(0)
    })

    it('gives up on a lookup whose connection stops answering, and counts again on a new connection', async () => {
        const teams = [
            (await createTestTeamFixture(hub.postgres)).team,
            (await createTestTeamFixture(hub.postgres)).team,
        ]
        for (const team of teams) {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                'UPDATE posthog_organization SET is_active = false WHERE id = $1',
                [team.organization_id],
                'setOrganizationActive'
            )
        }
        const [warmTeam, laterTeam] = teams
        const proxy = await startPostgresProxy(hub.DATABASE_URL)
        const router = new PostgresRouter({ DATABASE_URL: proxy.url, POSTGRES_CONNECTION_POOL_SIZE: 1 })
        const admission = new OrganizationAdmission('shadow', router, 200)
        const countBefore = await deactivatedWorkCount()

        let settledWhileStalled = false
        let countWhileStalled = 0
        try {
            admission.count([warmTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            await admission.settled()

            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            const requestArrived = proxy.stall().then(() => true)
            admission.count([laterTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            await jest.advanceTimersByTimeAsync(defaultConfig.LAZY_LOADER_DEFAULT_BUFFER_MS)
            let deadline: NodeJS.Timeout | undefined
            const arrived = await Promise.race([
                requestArrived,
                new Promise<boolean>((resolve) => {
                    deadline = realSetTimeout(() => resolve(false), 5_000)
                }),
            ])
            realClearTimeout(deadline)
            expect(arrived).toBe(true)
            let settled = false
            void admission.settled().then(() => {
                settled = true
            })
            for (let step = 0; step < 50 && !settled; step++) {
                await jest.advanceTimersByTimeAsync(100)
            }
            settledWhileStalled = settled
            countWhileStalled = (await deactivatedWorkCount()) - countBefore
            jest.useRealTimers()

            proxy.resume()
            admission.count([laterTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            await admission.settled()
        } finally {
            await proxy.close()
            await router.end()
        }

        expect(settledWhileStalled).toBe(true)
        expect(countWhileStalled).toEqual(1)
        expect((await deactivatedWorkCount()) - countBefore).toEqual(2)
    })

    describe('in enforce mode', () => {
        const STAGE = 'hog_flow_trigger'
        let admission: OrganizationAdmission

        const uncheckedCount = async (): Promise<number> => {
            const values = (await register.getSingleMetric('cdp_deactivated_organization_count_skipped_total')?.get())
                ?.values
            return values?.find((v) => v.labels.stage === STAGE)?.value ?? 0
        }

        const setOrganizationActive = async (team: Team, isActive: boolean | null): Promise<void> => {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                'UPDATE posthog_organization SET is_active = $1 WHERE id = $2',
                [isActive, team.organization_id],
                'setOrganizationActive'
            )
        }

        const teamWithOrganization = async (isActive: boolean | null): Promise<Team> => {
            const { team } = await createTestTeamFixture(hub.postgres)
            await setOrganizationActive(team, isActive)
            return team
        }

        const deactivated = (teams: Pick<Team, 'id'>[]): number[] => [
            ...admission.deactivatedTeams(
                teams.map((team) => team.id),
                STAGE
            ),
        ]

        const slowQueries = (ms: number): jest.SpyInstance => {
            const query = admission['query'].bind(admission)
            return jest.spyOn(admission as any, 'query').mockImplementation(async (...args: any[]) => {
                await new Promise((resolve) => realSetTimeout(resolve, ms))
                return await (query as any)(...args)
            })
        }

        beforeEach(() => {
            admission = createOrganizationAdmission('enforce', hub.postgres)
        })

        afterEach(async () => {
            await admission.stop()
        })

        it('skips teams of deactivated organizations and admits active, NULL and unknown teams', async () => {
            const teams = [
                await teamWithOrganization(false),
                await teamWithOrganization(true),
                await teamWithOrganization(null),
            ]
            await admission.start()

            expect(deactivated([...teams, { id: 999_999 }])).toEqual([teams[0].id])
        })

        it('reads the snapshot from the primary database', async () => {
            const connect = jest.spyOn(PostgresRouter.prototype, 'connect')

            await admission.start()

            expect(connect.mock.calls.map(([use]) => use)).toEqual([PostgresUse.COMMON_WRITE])
        })

        it('never admits a deactivated team over repeated batches while each refresh takes 300 ms', async () => {
            const team = await teamWithOrganization(false)
            await admission.start()
            const query = slowQueries(300)
            const uncheckedBefore = await uncheckedCount()

            const seen: number[][] = []
            const until = performance.now() + 3_000
            while (performance.now() < until) {
                seen.push(deactivated([team]))
                await new Promise((resolve) => realSetTimeout(resolve, 50))
            }

            expect(query.mock.calls.length).toBeGreaterThan(0)
            expect(seen.filter((ids) => ids[0] !== team.id)).toEqual([])
            expect((await uncheckedCount()) - uncheckedBefore).toEqual(0)
        })

        it('runs one refresh at a time', async () => {
            await admission.start()
            const query = slowQueries(100)

            await Promise.all([admission.refreshSnapshot(), admission.refreshSnapshot(), admission.refreshSnapshot()])

            expect(query).toHaveBeenCalledTimes(1)
        })

        it.each([true, null])(
            'admits a team on the next refresh once its organization has is_active %s',
            async (isActive) => {
                const team = await teamWithOrganization(false)
                await admission.start()
                const before = deactivated([team])

                await setOrganizationActive(team, isActive)
                await admission.refreshSnapshot()

                expect(before).toEqual([team.id])
                expect(deactivated([team])).toEqual([])
            }
        )

        it('fails open and counts every check once the snapshot is older than its age limit', async () => {
            let clock = 0
            jest.spyOn(performance, 'now').mockImplementation(() => clock)
            const teams = [await teamWithOrganization(false), await teamWithOrganization(false)]
            await admission.start()
            const query = jest.spyOn(admission as any, 'query').mockRejectedValue(new Error('primary unavailable'))
            const uncheckedBefore = await uncheckedCount()

            clock = SNAPSHOT_MAX_AGE_MS
            const atLimit = deactivated(teams)
            await admission.refreshSnapshot()
            clock = SNAPSHOT_MAX_AGE_MS + 1
            const pastLimit = deactivated([...teams, teams[0]])
            const uncheckedPastLimit = (await uncheckedCount()) - uncheckedBefore
            query.mockRestore()
            await admission.refreshSnapshot()

            expect(atLimit).toEqual(teams.map((team) => team.id))
            expect(pastLimit).toEqual([])
            expect(uncheckedPastLimit).toEqual(3)
            expect(deactivated(teams)).toEqual(teams.map((team) => team.id))
        })

        it.each([
            ['within', SNAPSHOT_MAX_AGE_MS, true],
            ['past', SNAPSHOT_MAX_AGE_MS + 1, false],
        ])(
            'aborts a watch on a deactivation only when the refresh ends %s the age limit',
            async (_when, refreshTakes, aborted) => {
                let clock = 0
                jest.spyOn(performance, 'now').mockImplementation(() => clock)
                const team = await teamWithOrganization(true)
                await admission.start()
                const watch = admission.watch(team.id, STAGE)
                await setOrganizationActive(team, false)
                const query = admission['query'].bind(admission)
                jest.spyOn(admission as any, 'query').mockImplementation(async (...args: any[]) => {
                    const rows = await (query as any)(...args)
                    clock += refreshTakes
                    return rows
                })

                await admission.refreshSnapshot()
                watch.release()

                expect(watch.signal.aborted).toBe(aborted)
            }
        )

        it('refreshes only on its timer, never from a check', async () => {
            let clock = 0
            jest.spyOn(performance, 'now').mockImplementation(() => clock)
            const team = await teamWithOrganization(false)
            await admission.start()
            const query = jest.spyOn(admission as any, 'query')

            clock = SNAPSHOT_MAX_AGE_MS - 1
            const checked = deactivated([team])

            expect(checked).toEqual([team.id])
            expect(query).not.toHaveBeenCalled()
        })

        it('runs no shadow lookup', async () => {
            const team = await teamWithOrganization(false)
            await admission.start()
            const query = jest.spyOn(admission as any, 'query')

            admission.count([team], (item) => item.id, STAGE)
            await admission.settled()

            expect(query).not.toHaveBeenCalled()
        })

        it('fails open and counts every check before the first snapshot loads', async () => {
            const team = await teamWithOrganization(false)
            jest.spyOn(admission as any, 'query').mockRejectedValue(new Error('primary unavailable'))
            const uncheckedBefore = await uncheckedCount()

            await admission.start()

            expect(deactivated([team])).toEqual([])
            expect((await uncheckedCount()) - uncheckedBefore).toEqual(1)
        })
    })
})
