import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'
import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { PoolClient } from 'pg'
import { register } from 'prom-client'

import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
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
import {
    ORGANIZATION_ACTIVE_QUERY_TAG,
    OrganizationAdmission,
    createOrganizationAdmission,
} from '../services/organization-admission'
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
        const lookup = proxy.hold(ORGANIZATION_ACTIVE_QUERY_TAG)

        const results = []
        let releasedByDeadline = false
        let countedWhileHeld = -1
        let skippedWhileHeld = -1
        let deadline: NodeJS.Timeout | undefined
        const deadlinePassed = new Promise<void>((resolve) => {
            deadline = setTimeout(() => {
                releasedByDeadline = true
                lookup.release()
                resolve()
            }, 60_000)
        })
        try {
            results.push(...(await worker.processInvocations([queuedFor(fn)])))
            await Promise.race([lookup.held, deadlinePassed])
            for (const hogFunction of [fn, uncached]) {
                results.push(...(await worker.processInvocations([queuedFor(hogFunction)])))
            }
            countedWhileHeld = (await deactivatedWorkCount()) - countBefore
            skippedWhileHeld = (await skippedCount()) - skippedBefore
        } finally {
            clearTimeout(deadline)
            lookup.release()
            await worker.organizationAdmission.settled()
            await closeHub(onePoolHub)
            await proxy.close()
        }

        expect(releasedByDeadline).toBe(false)
        expect(countedWhileHeld).toEqual(0)
        expect(skippedWhileHeld).toEqual(2)
        expect(results.map((x) => [x.invocation.functionId, x.finished, x.error])).toEqual([
            [fn.id, true, undefined],
            [fn.id, true, undefined],
            [uncached.id, true, undefined],
        ])
        expect((await skippedCount()) - skippedBefore).toEqual(2)
        expect((await deactivatedWorkCount()) - countBefore).toEqual(1)
    }, 30_000)

    it('ends a team query of the count that waits on the lock while the lock is still held, and counts again later', async () => {
        const admission = createOrganizationAdmission('shadow', hub.postgres, 60_000)
        const countBefore = await deactivatedWorkCount()
        const skippedBefore = await skippedCount()
        const lockHolder = await lockOrganizationTable('15s')

        let lockHeldWhenSettled = false
        let waitingWhenSettled = -1
        try {
            admission.count([team.id], (teamId) => teamId, 'hog_function_dispatch')
            await admission.settled()
            lockHeldWhenSettled = await isAlive(lockHolder)
            waitingWhenSettled = await teamQueriesWaitingOnLock()
        } finally {
            await releaseLock(lockHolder)
            await admission.settled()
        }
        const countWhileLocked = (await deactivatedWorkCount()) - countBefore
        const skippedWhileLocked = (await skippedCount()) - skippedBefore

        admission.count([team.id], (teamId) => teamId, 'hog_function_dispatch')
        await admission.settled()

        expect(lockHeldWhenSettled).toBe(true)
        expect(waitingWhenSettled).toEqual(0)
        expect(countWhileLocked).toEqual(0)
        expect(skippedWhileLocked).toEqual(1)
        expect((await deactivatedWorkCount()) - countBefore).toEqual(1)
    }, 30_000)

    const lockOrganizationTableNow = async (): Promise<boolean> => {
        const client = await hub.postgres.connect(PostgresUse.COMMON_WRITE)
        try {
            await client.query('BEGIN')
            return await client.query('LOCK TABLE posthog_organization IN ACCESS EXCLUSIVE MODE NOWAIT').then(
                () => true,
                () => false
            )
        } finally {
            await client.query('ROLLBACK').catch(() => undefined)
            client.release()
        }
    }

    it('holds no lock on the organization table while the replies of a lookup are withheld', async () => {
        const proxy = await startPostgresProxy(hub.DATABASE_URL)
        const router = new PostgresRouter({ DATABASE_URL: proxy.url, POSTGRES_CONNECTION_POOL_SIZE: 1 })
        const admission = new OrganizationAdmission('shadow', router, 60_000)
        const lookup = proxy.hold(ORGANIZATION_ACTIVE_QUERY_TAG)
        const countBefore = await deactivatedWorkCount()

        let answeredWhileWithheld = false
        let lockedWhileWithheld = false
        let deadline: NodeJS.Timeout | undefined
        try {
            admission.count([team.id], (teamId) => teamId, 'hog_function_dispatch')
            answeredWhileWithheld = await Promise.race([
                lookup.answered.then(() => true),
                new Promise<boolean>((resolve) => {
                    deadline = setTimeout(() => resolve(false), 5_000)
                }),
            ])
            lockedWhileWithheld = answeredWhileWithheld && (await lockOrganizationTableNow())
        } finally {
            clearTimeout(deadline)
            lookup.release()
            await admission.settled()
            await proxy.close()
            await router.end()
        }

        expect(answeredWhileWithheld).toBe(true)
        expect(lockedWhileWithheld).toBe(true)
        expect(proxy.errorCodes()).toEqual([])
        expect((await deactivatedWorkCount()) - countBefore).toEqual(1)
    })

    it('has Postgres cancel a lookup statement that runs past the lookup timeout a worker reads from its config', async () => {
        const schema = `slow_organization_lookup_${process.pid}`
        await hub.postgres.query(PostgresUse.COMMON_WRITE, `CREATE SCHEMA ${schema}`, [], 'createSlowSchema')
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `CREATE VIEW ${schema}.posthog_team AS SELECT * FROM public.posthog_team WHERE pg_sleep(3) IS NOT NULL`,
            [],
            'createSlowTeamView'
        )
        const slowUrl = new URL(hub.DATABASE_URL)
        slowUrl.searchParams.set('options', `-c search_path=${schema},public`)
        const proxy = await startPostgresProxy(slowUrl.toString())
        const slowHub = await createHub({
            POSTGRES_CONNECTION_POOL_SIZE: 1,
            DATABASE_URL: proxy.url,
            DATABASE_READONLY_URL: proxy.url,
        })
        const worker = new CdpCyclotronWorker(
            {
                ...slowHub,
                CDP_DEACTIVATED_ORGANIZATIONS_MODE: 'shadow',
                CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS: '200',
            },
            createCdpConsumerDeps(slowHub),
            createMockJobQueue()
        )
        const fn = await insertFetchFunction()
        const skippedBefore = await skippedCount()

        const results = []
        let statementsStillSleeping = -1
        try {
            results.push(...(await worker.processInvocations([queuedFor(fn)])))
            await worker.organizationAdmission.settled()
            const { rows } = await hub.postgres.query<{ sleeping: number }>(
                PostgresUse.COMMON_READ,
                `SELECT count(*)::int AS sleeping FROM pg_stat_activity WHERE wait_event = 'PgSleep'`,
                [],
                'statementsStillSleeping'
            )
            statementsStillSleeping = rows[0].sleeping
        } finally {
            await closeHub(slowHub)
            await proxy.close()
            await hub.postgres.query(PostgresUse.COMMON_WRITE, `DROP SCHEMA ${schema} CASCADE`, [], 'dropSlowSchema')
        }

        expect(results.map((x) => [x.invocation.functionId, x.finished, x.error])).toEqual([[fn.id, true, undefined]])
        expect(proxy.errorCodes()).toEqual(['57014'])
        expect(statementsStillSleeping).toEqual(0)
        expect((await skippedCount()) - skippedBefore).toEqual(1)
    }, 30_000)
})
