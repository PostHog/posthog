import { register } from 'prom-client'
import { clearTimeout as realClearTimeout, setTimeout as realSetTimeout } from 'timers'

import { defaultConfig } from '~/common/config/config'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { createTestTeamFixture } from '~/tests/helpers/sql'

import { Hub, Team } from '../../types'
import { PostgresProxy, startPostgresProxy } from '../_tests/postgres-proxy'
import {
    DEACTIVATED_ANSWER_FRESH_MS,
    LOOKUP_COOLDOWN_MS,
    OrganizationAdmission,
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
        let proxy: PostgresProxy
        let router: PostgresRouter
        let clock: number

        const metricOf = async (name: string): Promise<number> => {
            const values = (await register.getSingleMetric(name)?.get())?.values
            return values?.find((v) => v.labels.stage === STAGE)?.value ?? 0
        }
        const skippedAndUnchecked = async (): Promise<number[]> => [
            await metricOf('cdp_deactivated_organization_work_total'),
            await metricOf('cdp_deactivated_organization_count_skipped_total'),
        ]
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
        const admit = (admission: OrganizationAdmission, teamIds: number[]): Promise<number[]> =>
            admission.admitted(teamIds, (teamId) => teamId, STAGE)

        beforeEach(async () => {
            proxy = await startPostgresProxy(hub.DATABASE_URL)
            router = new PostgresRouter({ DATABASE_URL: proxy.url, POSTGRES_CONNECTION_POOL_SIZE: 1 })
            clock = Date.now()
            jest.spyOn(Date, 'now').mockImplementation(() => clock)
        })

        afterEach(async () => {
            await router.end()
            await proxy.close()
        })

        it('skips a deactivated team and admits active, NULL and missing teams', async () => {
            const deactivated = await teamWithOrganization(false)
            const active = await teamWithOrganization(true)
            const withNull = await teamWithOrganization(null)
            const admission = createOrganizationAdmission('enforce', router)

            const admitted = await admit(admission, [deactivated.id, active.id, withNull.id, 2_000_000_000])

            expect(admitted).toEqual([active.id, withNull.id, 2_000_000_000])
        })

        it.each<[boolean | null, string]>([
            [true, 'answers'],
            [null, 'answers'],
            [true, 'fails'],
            [null, 'fails'],
        ])(
            'admits a reactivated team (is_active %s) once its deactivated answer is no longer fresh, when the refresh %s',
            async (reactivatedAs, refresh) => {
                const team = await teamWithOrganization(false)
                const admission = createOrganizationAdmission('enforce', router)
                const skippedWhileDeactivated = await admit(admission, [team.id])

                await setOrganizationActive(team, reactivatedAs)
                clock += DEACTIVATED_ANSWER_FRESH_MS + 1
                if (refresh === 'fails') {
                    await proxy.close()
                }
                const admittedAfterReactivation = await admit(admission, [team.id])

                expect(skippedWhileDeactivated).toEqual([])
                expect(admittedAfterReactivation).toEqual([team.id])
            }
        )

        it('keeps skipping a team while its deactivated answer is fresh, without a new lookup', async () => {
            const team = await teamWithOrganization(false)
            const admission = createOrganizationAdmission('enforce', router)
            await admit(admission, [team.id])

            await proxy.close()
            clock += DEACTIVATED_ANSWER_FRESH_MS
            const admitted = await admit(admission, [team.id])

            expect(admitted).toEqual([])
        })

        it('admits every team of a batch once the budget runs out while the lookup stalls, and counts them unchecked', async () => {
            const deactivated = await teamWithOrganization(false)
            const active = await teamWithOrganization(true)
            const withNull = await teamWithOrganization(null)
            const admission = createOrganizationAdmission('enforce', router, 60_000, 100)
            const [skippedBefore, uncheckedBefore] = await skippedAndUnchecked()
            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask', 'Date'] })
            const stalled = proxy.stall()

            let admitted: number[] | undefined
            void admit(admission, [deactivated.id, active.id, withNull.id]).then((ids) => {
                admitted = ids
            })
            await stalled
            await jest.advanceTimersByTimeAsync(99)
            const admittedBeforeBudget = admitted
            await jest.advanceTimersByTimeAsync(1)

            const [skippedAfter, uncheckedAfter] = await skippedAndUnchecked()
            expect(admittedBeforeBudget).toBeUndefined()
            expect(admitted).toEqual([deactivated.id, active.id, withNull.id])
            expect([skippedAfter - skippedBefore, uncheckedAfter - uncheckedBefore]).toEqual([0, 3])
            jest.useRealTimers()
            proxy.resume()
        })

        it('admits without a lookup during the cooldown after a failed lookup, then looks up again', async () => {
            const deactivated = await teamWithOrganization(false)
            const admission = createOrganizationAdmission('enforce', router, 100, 100)
            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask', 'Date'] })
            const stalled = proxy.stall()

            let admittedWhileStalled: number[] | undefined
            void admit(admission, [deactivated.id]).then((ids) => {
                admittedWhileStalled = ids
            })
            await stalled
            await jest.advanceTimersByTimeAsync(10_000)
            await admission.settled()
            proxy.resume()
            let admittedDuringCooldown: number[] | undefined
            void admit(admission, [deactivated.id]).then((ids) => {
                admittedDuringCooldown = ids
            })
            await jest.advanceTimersByTimeAsync(0)
            jest.useRealTimers()
            clock += LOOKUP_COOLDOWN_MS
            const admittedAfterCooldown = await admit(admission, [deactivated.id])

            expect(admittedWhileStalled).toEqual([deactivated.id])
            expect(admittedDuringCooldown).toEqual([deactivated.id])
            expect(admittedAfterCooldown).toEqual([])
        })
    })
})
