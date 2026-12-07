import { get, omit, set } from 'lodash'
import { Pool } from 'pg'

import { defaultConfig } from '~/common/config/config'
import { parseJSON } from '~/common/utils/json-parse'

import { EncryptedFields } from '../../utils/encryption-utils'
import {
    INTEGRATION_REF_KEY,
    INTEGRATION_REF_SIG_KEY,
    isIntegrationRef,
    isSignedIntegrationRef,
    signIntegrationRef,
} from '../../utils/integration-input-refs'
import type { SealedContent, SerializedJobState } from './job-codec'

// Where job state keeps signed integration references (see sanitizeInvocationForPersistence).
const INPUT_PATHS = [
    ['state', 'globals', 'inputs'],
    ['state', 'currentAction', 'hogFunctionState', 'globals', 'inputs'],
]

type Rings = { sealed: EncryptedFields[]; salt: EncryptedFields[] }
type Job = { id: string; teamId: number }

const ring = (keys: string): EncryptedFields[] =>
    keys
        .split(',')
        .map((key) => key.trim())
        .filter(Boolean)
        .map((key) => new EncryptedFields(key))

const keyLabel = (index: number): string => (index < 0 ? 'none' : `key${index}`)

// A token or signature that no configured key accepts stays as it is, so the job fails closed as it would have.
function resealJobState(raw: Buffer, job: Job, rings: Rings): { before: string[]; after: string[]; state?: Buffer } {
    const blob: SerializedJobState & { sealedVariables?: string } = parseJSON(raw.toString('utf-8'))
    const before: string[] = []

    let content: SealedContent | undefined
    if (blob.sealed !== undefined) {
        let index = -1
        for (const [i, key] of rings.sealed.entries()) {
            const opened = key.tryDecrypt(blob.sealed)
            if (opened.ok) {
                index = i
                content = parseJSON(opened.value)
                break
            }
        }
        if (!content || content.teamId !== job.teamId || content.id !== job.id) {
            return { before: ['sealed:none'], after: ['sealed:none'] }
        }
        before.push(`sealed:${keyLabel(index)}`)
        for (const [path, value] of content.fields) {
            set(blob, path, value)
        }
    }

    // A batch resolver row keeps its variables in a token of its own, bound inside the token, so it moves as is.
    const token = blob.sealedVariables
    if (token !== undefined) {
        const index = rings.sealed.findIndex((key) => key.tryDecrypt(token).ok)
        before.push(`variables:${keyLabel(index)}`)
        if (index > 0) {
            blob.sealedVariables = rings.sealed[0].encrypt(rings.sealed[index].decrypt(token)!)
        }
    }

    for (const inputsPath of INPUT_PATHS) {
        const inputs: Record<string, unknown> | undefined = get(blob, inputsPath)
        for (const [inputKey, value] of Object.entries(inputs ?? {})) {
            for (const ref of (Array.isArray(value) ? value : [value]).filter(isIntegrationRef)) {
                const index = rings.salt.findIndex((key) => isSignedIntegrationRef(key, job.teamId, inputKey, ref))
                before.push(`ref:${keyLabel(index)}`)
                if (index > 0) {
                    ref[INTEGRATION_REF_SIG_KEY] = signIntegrationRef(
                        rings.salt[0],
                        job.teamId,
                        inputKey,
                        ref[INTEGRATION_REF_KEY]
                    )
                }
            }
        }
    }

    const after = before.map((label) => label.replace(/key\d+$/, 'key0'))
    if (after.every((label, i) => label === before[i])) {
        return { before, after }
    }
    let next: object = blob
    if (content) {
        const paths = content.fields.map(([path]) => path)
        const fields = paths.map((path): [string[], unknown] => [path, get(blob, path)])
        const resealed = rings.sealed[0].encrypt(JSON.stringify({ ...content, fields }))
        // lodash reads each element of one array argument as a deep path, which its types do not express.
        next = { ...omit(blob, paths as unknown as string[]), sealed: resealed }
    }
    return { before, after, state: Buffer.from(JSON.stringify(next)) }
}

export type ResealReport = {
    scanned: number
    changed: number
    written: number
    conflicts: number
    unreadable: string[]
    before: Record<string, number>
    after: Record<string, number>
}

// Covers due and claimed jobs too, so a dry run with no job on an older key means the queue no longer needs it.
export async function resealAvailableJobs(
    pool: Pick<Pool, 'query'>,
    keys: { sealedStateKeys: string; saltKeys: string },
    { apply = false, batchSize = 500 }: { apply?: boolean; batchSize?: number } = {}
): Promise<ResealReport> {
    const rings = { sealed: ring(keys.sealedStateKeys), salt: ring(keys.saltKeys) }
    if (!rings.sealed.length || !rings.salt.length) {
        throw new Error('Both key rings need at least one key.')
    }
    const report: ResealReport = {
        scanned: 0,
        changed: 0,
        written: 0,
        conflicts: 0,
        unreadable: [],
        before: {},
        after: {},
    }
    const count = (into: Record<string, number>, labels: string[]): void =>
        labels.forEach((label) => (into[label] = (into[label] ?? 0) + 1))

    // Workers seal newer jobs with the first keys already. The bound is on `created` because keyed sends use UUIDv5
    // ids, which do not sort by age, and a busy queue would otherwise never let the scan end.
    const { rows: start } = await pool.query(`SELECT now()::text AS started`)
    let lastId = '00000000-0000-0000-0000-000000000000'
    for (;;) {
        const { rows } = await pool.query(
            `SELECT id, team_id, status, state FROM cyclotron_jobs
             WHERE status IN ('available', 'running') AND state IS NOT NULL AND id > $1 AND created <= $3
             ORDER BY id LIMIT $2`,
            [lastId, batchSize, start[0].started]
        )
        for (const row of rows) {
            report.scanned++
            let result: ReturnType<typeof resealJobState>
            try {
                result = resealJobState(row.state, { id: row.id, teamId: row.team_id }, rings)
            } catch {
                // The error can quote decrypted state, so only the job id leaves this function.
                report.unreadable.push(row.id)
                continue
            }
            if (row.status === 'running') {
                // The janitor can requeue a claimed job with this state, so it counts until a worker rewrites it.
                const labels = result.before.map((label) => `running:${label}`)
                count(report.before, labels)
                count(report.after, labels)
                continue
            }
            count(report.before, result.before)
            let after = result.after
            if (result.state) {
                report.changed++
                if (apply) {
                    // A worker that holds, claimed or re-parked the job makes the write miss instead of waiting.
                    const { rowCount } = await pool.query(
                        `UPDATE cyclotron_jobs SET state = $2 WHERE id = (
                             SELECT id FROM cyclotron_jobs WHERE id = $1 AND status = 'available' AND state = $3
                             FOR UPDATE SKIP LOCKED)`,
                        [row.id, result.state, row.state]
                    )
                    if (rowCount) {
                        report.written++
                    } else {
                        report.conflicts++
                        after = result.before
                    }
                }
            }
            count(report.after, after)
        }
        if (rows.length < batchSize) {
            return report
        }
        lastId = rows[rows.length - 1].id
    }
}

// Run with `node dist/cdp/services/cyclotron-v2/reseal-available-jobs.js [--apply]`.
if (require.main === module) {
    const { CYCLOTRON_NODE_DATABASE_URL, CDP_SEALED_STATE_KEYS, ENCRYPTION_SALT_KEYS } = defaultConfig
    if (!CYCLOTRON_NODE_DATABASE_URL) {
        console.error('Set CYCLOTRON_NODE_DATABASE_URL.')
        process.exit(1)
    }
    const pool = new Pool({ connectionString: CYCLOTRON_NODE_DATABASE_URL })
    resealAvailableJobs(
        pool,
        { sealedStateKeys: CDP_SEALED_STATE_KEYS, saltKeys: ENCRYPTION_SALT_KEYS },
        { apply: process.argv.includes('--apply') }
    )
        .then((report) => console.log(JSON.stringify(report)))
        .catch((error) => {
            console.error(error)
            process.exitCode = 1
        })
        .finally(() => pool.end())
}
