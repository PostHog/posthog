import { AddressInfo, Socket, createConnection, createServer } from 'net'
import { register } from 'prom-client'

import { defaultConfig } from '~/common/config/config'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { createTestTeamFixture } from '~/tests/helpers/sql'

import { Hub } from '../../types'
import { OrganizationAdmission, createOrganizationAdmission } from './organization-admission'

type StallingProxy = {
    url: string
    connections: () => number
    stall: () => Promise<void>
    resume: () => void
    close: () => Promise<void>
}

const startStallingProxy = async (databaseUrl: string): Promise<StallingProxy> => {
    const target = new URL(databaseUrl)
    const sockets: Socket[] = []
    let stalled = false
    let requestWhileStalled: (() => void) | undefined
    let connections = 0
    const server = createServer((downstream) => {
        connections++
        const upstream = createConnection(Number(target.port || 5432), target.hostname)
        sockets.push(downstream, upstream)
        downstream.on('data', (chunk) => {
            upstream.write(chunk)
            if (stalled) {
                requestWhileStalled?.()
            }
        })
        upstream.on('data', (chunk) => {
            if (!stalled) {
                downstream.write(chunk)
            }
        })
        downstream.on('error', () => undefined)
        upstream.on('error', () => undefined)
        downstream.on('close', () => upstream.destroy())
        upstream.on('close', () => downstream.destroy())
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    const url = new URL(databaseUrl)
    url.hostname = '127.0.0.1'
    url.port = String((server.address() as AddressInfo).port)
    return {
        url: url.toString(),
        connections: () => connections,
        stall: () => {
            stalled = true
            return new Promise<void>((resolve) => {
                requestWhileStalled = resolve
            })
        },
        resume: () => {
            stalled = false
        },
        close: async () => {
            sockets.forEach((socket) => socket.destroy())
            await new Promise<void>((resolve) => server.close(() => resolve()))
        },
    }
}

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

    it('opens no database connection in off mode', async () => {
        const { team } = await createTestTeamFixture(hub.postgres)
        const proxy = await startStallingProxy(hub.DATABASE_URL)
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
        const proxy = await startStallingProxy(hub.DATABASE_URL)
        const router = new PostgresRouter({ DATABASE_URL: proxy.url, POSTGRES_CONNECTION_POOL_SIZE: 1 })
        const admission = new OrganizationAdmission('shadow', router, 200)
        const countBefore = await deactivatedWorkCount()

        let settledWhileStalled = false
        let countWhileStalled = 0
        try {
            admission.count([warmTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            await admission.settled()

            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            const requestArrived = proxy.stall()
            admission.count([laterTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            await jest.advanceTimersByTimeAsync(defaultConfig.LAZY_LOADER_DEFAULT_BUFFER_MS)
            await requestArrived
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
})
