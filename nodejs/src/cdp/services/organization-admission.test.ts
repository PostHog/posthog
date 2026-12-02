import { AddressInfo, Socket, createConnection, createServer } from 'net'
import { register } from 'prom-client'

import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { createTestTeamFixture } from '~/tests/helpers/sql'

import { Hub } from '../../types'
import { OrganizationAdmission } from './organization-admission'

type StallingProxy = { url: string; stall: () => void; resume: () => void; close: () => Promise<void> }

const startStallingProxy = async (databaseUrl: string): Promise<StallingProxy> => {
    const target = new URL(databaseUrl)
    const sockets: Socket[] = []
    let stalled = false
    const server = createServer((downstream) => {
        const upstream = createConnection(Number(target.port || 5432), target.hostname)
        sockets.push(downstream, upstream)
        downstream.on('data', (chunk) => upstream.write(chunk))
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
        stall: () => {
            stalled = true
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
        await closeHub(hub)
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

            proxy.stall()
            admission.count([laterTeam.id], (teamId) => teamId, 'hog_function_dispatch')
            settledWhileStalled = await Promise.race([
                admission.settled().then(() => true),
                new Promise<boolean>((resolve) => setTimeout(() => resolve(false), 5_000)),
            ])
            countWhileStalled = (await deactivatedWorkCount()) - countBefore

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
