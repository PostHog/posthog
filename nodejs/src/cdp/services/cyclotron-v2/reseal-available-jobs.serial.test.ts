import { Pool } from 'pg'
import { v7 as uuidv7 } from 'uuid'

import { parseJSON } from '~/common/utils/json-parse'

import { CyclotronJobInvocation } from '../../types'
import { EncryptedFields } from '../../utils/encryption-utils'
import { isSignedIntegrationRef, signIntegrationRef } from '../../utils/integration-input-refs'
import { BatchResolverState, openResolverVariables, sealResolverVariables } from '../hogflows/batch-resolver.types'
import { decodeJobState, encodeJob, sealInvocation } from './job-codec'
import { resealAvailableJobs } from './reseal-available-jobs'

const DB_URL = 'postgres://posthog:posthog@localhost:5432/test_cyclotron_node'

const OLD_SEAL = 'oldseal0oldseal0oldseal0oldseal0'
const NEW_SEAL = 'newseal0newseal0newseal0newseal0'
const OLD_SALT = 'oldsalt0oldsalt0oldsalt0oldsalt0'
const NEW_SALT = 'newsalt0newsalt0newsalt0newsalt0'
const ROTATED = { sealedStateKeys: ` ,${NEW_SEAL}, ${OLD_SEAL}`, saltKeys: `${NEW_SALT}, ${OLD_SALT} ` }

const TEAM_ID = 2

function parkedInvocation(event: string): CyclotronJobInvocation {
    const id = uuidv7()
    return {
        id,
        teamId: TEAM_ID,
        functionId: uuidv7(),
        queue: 'hogflow',
        queuePriority: 0,
        state: {
            event: { uuid: id, event, distinct_id: 'user-1', properties: { code: '123456' } },
            globals: {
                inputs: {
                    slack: {
                        $integration_ref: 5,
                        $integration_ref_sig: signIntegrationRef(new EncryptedFields(OLD_SALT), TEAM_ID, 'slack', 5),
                    },
                },
            },
        },
    } as CyclotronJobInvocation
}

describe('resealAvailableJobs', () => {
    let pool: Pool

    beforeAll(() => {
        pool = new Pool({ connectionString: DB_URL })
    })

    afterAll(async () => {
        await pool.end()
    })

    beforeEach(async () => {
        await pool.query('DELETE FROM cyclotron_jobs')
    })

    async function insert(
        invocation: CyclotronJobInvocation,
        status: 'available' | 'running',
        scheduled = "now() + interval '30 days'"
    ): Promise<void> {
        const job = encodeJob(invocation)
        await pool.query(
            `INSERT INTO cyclotron_jobs (id, team_id, function_id, queue_name, status, priority, scheduled, created, last_transition, state)
             VALUES ($1, $2, $3, $4, $5, 0, ${scheduled}, now(), now(), $6)`,
            [job.id, job.teamId, job.functionId, job.queueName, status, job.state]
        )
    }

    async function storedState(id: string): Promise<Buffer> {
        const { rows } = await pool.query('SELECT state FROM cyclotron_jobs WHERE id = $1', [id])
        return rows[0].state
    }

    it('moves available jobs to the first keys, so they still open once the old keys are gone', async () => {
        const sealed = sealInvocation(parkedInvocation('$transactional_email'), new EncryptedFields(OLD_SEAL))
        const plain = parkedInvocation('$pageview')
        const due = sealInvocation(parkedInvocation('$transactional_email'), new EncryptedFields(OLD_SEAL))
        const running = sealInvocation(parkedInvocation('$transactional_email'), new EncryptedFields(OLD_SEAL))
        await insert(sealed, 'available')
        await insert(plain, 'available')
        await insert(due, 'available', "now() - interval '1 minute'")
        const malformed = parkedInvocation('$pageview')
        await insert(malformed, 'available')
        await pool.query('UPDATE cyclotron_jobs SET state = $2 WHERE id = $1', [malformed.id, Buffer.from('{not json')])
        await insert(running, 'running')
        const runningBefore = await storedState(running.id)
        const plainBefore = await storedState(plain.id)

        const dryRun = await resealAvailableJobs(pool, ROTATED)

        expect(dryRun).toEqual({
            scanned: 5,
            changed: 3,
            written: 0,
            conflicts: 0,
            unreadable: [malformed.id],
            before: { 'sealed:key1': 2, 'ref:key1': 3, 'running:sealed:key1': 1, 'running:ref:key1': 1 },
            after: { 'sealed:key0': 2, 'ref:key0': 3, 'running:sealed:key1': 1, 'running:ref:key1': 1 },
        })
        expect(await storedState(plain.id)).toEqual(plainBefore)

        const applied = await resealAvailableJobs(pool, ROTATED, { apply: true })

        expect(applied).toMatchObject({ scanned: 5, changed: 3, written: 3, conflicts: 0 })
        expect(await storedState(running.id)).toEqual(runningBefore)
        const newSalt = new EncryptedFields(NEW_SALT)
        for (const job of [sealed, plain, due]) {
            const opened = decodeJobState(
                { id: job.id, teamId: TEAM_ID, state: await storedState(job.id) },
                new EncryptedFields(NEW_SEAL)
            )
            expect(opened.stateUnreadable).toBeUndefined()
            expect(opened.state?.event?.properties).toEqual({ code: '123456' })
            expect(isSignedIntegrationRef(newSalt, TEAM_ID, 'slack', opened.state?.globals?.inputs?.slack)).toBe(true)
        }
    })

    it("moves a batch resolver's sealed variables to the first key", async () => {
        const id = uuidv7()
        const state = { teamId: TEAM_ID, batchJobId: id, hogFlowId: uuidv7(), variables: { code: '123456' } }
        const sealed = sealResolverVariables(state as unknown as BatchResolverState, new EncryptedFields(OLD_SEAL))
        await pool.query(
            `INSERT INTO cyclotron_jobs (id, team_id, function_id, queue_name, status, priority, scheduled, created, last_transition, state)
             VALUES ($1, $2, $3, 'hogflow_batch_resolve', 'available', 0, now() + interval '1 day', now(), now(), $4)`,
            [id, TEAM_ID, state.hogFlowId, Buffer.from(JSON.stringify(sealed))]
        )

        const applied = await resealAvailableJobs(pool, ROTATED, { apply: true })

        expect(applied).toMatchObject({ before: { 'variables:key1': 1 }, after: { 'variables:key0': 1 }, written: 1 })
        const stored = parseJSON((await storedState(id)).toString())
        expect(openResolverVariables(stored, new EncryptedFields(NEW_SEAL))).toEqual({ code: '123456' })
    })

    it('leaves a row alone when it changed between the read and the write', async () => {
        const sealed = sealInvocation(parkedInvocation('$transactional_email'), new EncryptedFields(OLD_SEAL))
        await insert(sealed, 'available')
        const reparked = Buffer.from('{"state":null}')
        const racingPool = {
            query: async (sql: string, params?: unknown[]) => {
                if (sql.trimStart().startsWith('UPDATE')) {
                    await pool.query('UPDATE cyclotron_jobs SET state = $2 WHERE id = $1', [sealed.id, reparked])
                }
                return pool.query(sql, params)
            },
        } as unknown as Pool

        const result = await resealAvailableJobs(racingPool, ROTATED, { apply: true })

        expect(result).toMatchObject({
            changed: 1,
            written: 0,
            conflicts: 1,
            after: { 'sealed:key1': 1, 'ref:key1': 1 },
        })
        expect(await storedState(sealed.id)).toEqual(reparked)
    })

    it('skips a row that a worker holds locked', async () => {
        const sealed = sealInvocation(parkedInvocation('$transactional_email'), new EncryptedFields(OLD_SEAL))
        await insert(sealed, 'available')
        const worker = await pool.connect()
        try {
            await worker.query('BEGIN')
            await worker.query('SELECT 1 FROM cyclotron_jobs WHERE id = $1 FOR UPDATE', [sealed.id])

            const result = await resealAvailableJobs(pool, ROTATED, { apply: true })

            expect(result).toMatchObject({ written: 0, conflicts: 1, after: { 'sealed:key1': 1, 'ref:key1': 1 } })
        } finally {
            await worker.query('ROLLBACK')
            worker.release()
        }
    })

    it('stops at the jobs that existed when it started', async () => {
        await insert(
            sealInvocation(parkedInvocation('$transactional_email'), new EncryptedFields(OLD_SEAL)),
            'available'
        )
        // Keyed sends use UUIDv5 ids, which sort above every UUIDv7 id.
        await insert({ ...parkedInvocation('$pageview'), id: '87a4673e-3a05-52a6-9f6d-385423b9a40a' }, 'available')
        let added = false
        const busyPool = {
            query: async (sql: string, params?: unknown[]) => {
                if (!added && sql.includes('id > $1')) {
                    added = true
                    await insert(parkedInvocation('$pageview'), 'available')
                }
                return pool.query(sql, params)
            },
        } as unknown as Pool

        const result = await resealAvailableJobs(busyPool, ROTATED, { batchSize: 1 })

        expect(result.scanned).toBe(2)
    })

    it('refuses to run when a key ring has no key', async () => {
        await expect(
            resealAvailableJobs(pool, { sealedStateKeys: ' , ,', saltKeys: ROTATED.saltKeys })
        ).rejects.toThrow('Both key rings need at least one key.')
    })
})
