import { register } from 'prom-client'

import { defaultConfig } from '~/common/config/config'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { createTestTeamFixture } from '~/tests/helpers/sql'

import { Hub } from '../../types'
import { startPostgresProxy } from '../_tests/postgres-proxy'
import { OrganizationAdmission, createOrganizationAdmission, parseLookupTimeoutMs } from './organization-admission'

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

            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask', 'hrtime'] })
            let requestArrived = false
            void proxy.stall().then(() => {
                requestArrived = true
            })
            admission.count([laterTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            await jest.advanceTimersByTimeAsync(defaultConfig.LAZY_LOADER_DEFAULT_BUFFER_MS)
            const waitUntil = process.hrtime.bigint() + 5_000_000_000n
            while (!requestArrived && process.hrtime.bigint() < waitUntil) {
                await new Promise((resolve) => setImmediate(resolve))
            }
            expect(requestArrived).toBe(true)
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

    it('has Postgres end the transaction of a lookup whose replies and disconnect never arrive', async () => {
        const [warmTeam, laterTeam] = [
            (await createTestTeamFixture(hub.postgres)).team,
            (await createTestTeamFixture(hub.postgres)).team,
        ]
        const proxy = await startPostgresProxy(hub.DATABASE_URL)
        const router = new PostgresRouter({ DATABASE_URL: proxy.url, POSTGRES_CONNECTION_POOL_SIZE: 1 })
        const admission = new OrganizationAdmission('shadow', router, 200)

        let serverSession = 'still open'
        let deadline: NodeJS.Timeout | undefined
        try {
            admission.count([warmTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            await admission.settled()

            const serverClosed = proxy.serverClosed().then(() => 'ended by Postgres')
            void proxy.stall()
            admission.count([laterTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            await admission.settled()
            serverSession = await Promise.race([
                serverClosed,
                new Promise<string>((resolve) => {
                    deadline = setTimeout(() => resolve('still open'), 3_000)
                }),
            ])
        } finally {
            clearTimeout(deadline)
            await proxy.close()
            await router.end()
        }

        expect(serverSession).toEqual('ended by Postgres')
    })
})
