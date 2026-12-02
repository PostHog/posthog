import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'
import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { PoolClient } from 'pg'
import { register } from 'prom-client'

import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { createTestTeamFixture } from '~/tests/helpers/sql'

import { Hub, Team } from '../../types'
import { HOG_EXAMPLES, HOG_FILTERS_EXAMPLES, HOG_INPUTS_EXAMPLES } from '../_tests/examples'
import {
    createExampleInvocation,
    createHogExecutionGlobals,
    createHogFunction,
    insertHogFunction,
} from '../_tests/fixtures'
import { startPostgresProxy } from '../_tests/postgres-proxy'
import { ORGANIZATION_ACTIVE_QUERY_TAG, createOrganizationAdmission } from '../services/organization-admission'
import { CyclotronJobInvocationHogFunction, HogFunctionInvocationGlobalsWithInputs, HogFunctionType } from '../types'
import { CdpCyclotronWorker } from './cdp-cyclotron-worker.consumer'

describe('CdpCyclotronWorker in shadow mode while the organization table is locked', () => {
    let hub: Hub
    let team: Team
    let globals: HogFunctionInvocationGlobalsWithInputs

    const dispatchCount = async (metric: string): Promise<number> => {
        const values = (await register.getSingleMetric(metric)?.get())?.values
        return values?.find((v) => v.labels.stage === 'hog_function_dispatch')?.value ?? 0
    }
    const deactivatedWorkCount = (): Promise<number> => dispatchCount('cdp_deactivated_organization_work_total')
    const skippedCount = (): Promise<number> => dispatchCount('cdp_deactivated_organization_count_skipped_total')

    const insertFetchFunction = (): Promise<HogFunctionType> =>
        insertHogFunction(
            hub.postgres,
            team.id,
            createHogFunction({
                ...HOG_EXAMPLES.simple_fetch,
                ...HOG_INPUTS_EXAMPLES.simple_fetch,
                ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
            })
        )

    const queuedFor = (hogFunction: HogFunctionType): CyclotronJobInvocationHogFunction => {
        const { hogFunction: _unloaded, ...rest } = createExampleInvocation(hogFunction, globals)
        return { ...rest, queueSource: 'postgres' } as CyclotronJobInvocationHogFunction
    }

    const teamQueriesWaitingOnLock = async (): Promise<number> => {
        const { rows } = await hub.postgres.query<{ waiting: number }>(
            PostgresUse.COMMON_READ,
            `SELECT count(*)::int AS waiting FROM pg_locks WHERE relation = 'posthog_organization'::regclass AND NOT granted`,
            [],
            'teamQueriesWaitingOnLock'
        )
        return rows[0].waiting
    }

    beforeEach(async () => {
        hub = await createHub()
        team = (await createTestTeamFixture(hub.postgres)).team
        globals = { ...createHogExecutionGlobals({}), inputs: { url: 'https://posthog.com' } }
        mockFetch.mockResolvedValue({
            status: 200,
            json: () => Promise.resolve({}),
            text: () => Promise.resolve(JSON.stringify({})),
            headers: {},
        } as any)
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            'UPDATE posthog_organization SET is_active = false WHERE id = $1',
            [team.organization_id],
            'setOrganizationActive'
        )
    })

    afterEach(async () => {
        jest.restoreAllMocks()
        await closeHub(hub)
    })

    const lockOrganizationTable = async (idleTimeout: string): Promise<PoolClient> => {
        const lockHolder = await hub.postgres.connect(PostgresUse.COMMON_WRITE)
        await lockHolder.query('BEGIN')
        await lockHolder.query(`SET LOCAL idle_in_transaction_session_timeout = '${idleTimeout}'`)
        await lockHolder.query('LOCK TABLE posthog_organization IN ACCESS EXCLUSIVE MODE')
        return lockHolder
    }

    const isAlive = (lockHolder: PoolClient): Promise<boolean> =>
        lockHolder.query('SELECT 1').then(
            () => true,
            () => false
        )

    const releaseLock = async (lockHolder: PoolClient): Promise<void> => {
        await lockHolder.query('ROLLBACK').catch(() => undefined)
        lockHolder.release(true)
    }

    it('keeps delivering on a one-connection pool while the team query of the count gets no reply', async () => {
        const fn = await insertFetchFunction()
        const uncached = await insertFetchFunction()
        const countBefore = await deactivatedWorkCount()
        const skippedBefore = await skippedCount()
        const proxy = await startPostgresProxy(hub.DATABASE_URL)
        const onePoolHub = await createHub({
            POSTGRES_CONNECTION_POOL_SIZE: 1,
            DATABASE_URL: proxy.url,
            DATABASE_READONLY_URL: proxy.url,
        })
        const worker = new CdpCyclotronWorker(
            {
                ...onePoolHub,
                HOG_INVOCATION_RESULTS_ENABLED: true,
                CDP_DEACTIVATED_ORGANIZATIONS_MODE: 'shadow',
                CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS: '60000',
            },
            createCdpConsumerDeps(onePoolHub),
            createMockJobQueue()
        )
        const lookup = proxy.hold(`${ORGANIZATION_ACTIVE_QUERY_TAG} SELECT`)

        const results = []
        let lookupSettled = false
        let releasedByDeadline = false
        let lookupSettledDuringDelivery = true
        let deadline: NodeJS.Timeout | undefined
        try {
            results.push(...(await worker.processInvocations([queuedFor(fn)])))
            void worker.organizationAdmission.settled().then(() => {
                lookupSettled = true
            })
            await Promise.race([
                lookup.held,
                new Promise((_, reject) => {
                    deadline = setTimeout(() => reject(new Error('the team query never reached Postgres')), 10_000)
                }),
            ])
            clearTimeout(deadline)
            deadline = setTimeout(() => {
                releasedByDeadline = true
                lookup.release()
            }, 10_000)
            for (const hogFunction of [fn, uncached]) {
                results.push(...(await worker.processInvocations([queuedFor(hogFunction)])))
            }
            lookupSettledDuringDelivery = lookupSettled
        } finally {
            clearTimeout(deadline)
            lookup.release()
            await worker.organizationAdmission.settled()
            await closeHub(onePoolHub)
            await proxy.close()
        }

        expect(releasedByDeadline).toBe(false)
        expect(lookupSettledDuringDelivery).toBe(false)
        expect(results.map((x) => [x.invocation.functionId, x.finished, x.error])).toEqual([
            [fn.id, true, undefined],
            [fn.id, true, undefined],
            [uncached.id, true, undefined],
        ])
        expect((await skippedCount()) - skippedBefore).toEqual(2)
        expect((await deactivatedWorkCount()) - countBefore).toEqual(1)
    })

    it('ends a team query of the count that waits on the lock well before its statement timeout, and counts again later', async () => {
        const admission = createOrganizationAdmission('shadow', hub.postgres, 60_000)
        const countBefore = await deactivatedWorkCount()
        const skippedBefore = await skippedCount()
        const lockHolder = await lockOrganizationTable('15s')

        let settledInTime = false
        let lockHeldWhenSettled = false
        let waitingWhenSettled = -1
        let deadline: NodeJS.Timeout | undefined
        try {
            admission.count([team.id], (teamId) => teamId, 'hog_function_dispatch')
            settledInTime = await Promise.race([
                admission.settled().then(() => true),
                new Promise<boolean>((resolve) => {
                    deadline = setTimeout(() => resolve(false), 3_000)
                }),
            ])
            lockHeldWhenSettled = await isAlive(lockHolder)
            waitingWhenSettled = await teamQueriesWaitingOnLock()
        } finally {
            clearTimeout(deadline)
            await releaseLock(lockHolder)
            await admission.settled()
        }
        const countWhileLocked = (await deactivatedWorkCount()) - countBefore
        const skippedWhileLocked = (await skippedCount()) - skippedBefore

        admission.count([team.id], (teamId) => teamId, 'hog_function_dispatch')
        await admission.settled()

        expect(settledInTime).toBe(true)
        expect(lockHeldWhenSettled).toBe(true)
        expect(waitingWhenSettled).toEqual(0)
        expect(countWhileLocked).toEqual(0)
        expect(skippedWhileLocked).toEqual(1)
        expect((await deactivatedWorkCount()) - countBefore).toEqual(1)
    })
})
