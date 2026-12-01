import { Pool } from 'pg'
import { Counter } from 'prom-client'
import { z } from 'zod'

import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

export const WorkflowStepResumeSchema = z.object({
    origin_key: z.string().min(1),
    status: z.enum(['completed', 'failed', 'cancelled']),
    result: z.record(z.string(), z.unknown()).optional().nullable(),
})

export type StepResume = z.infer<typeof WorkflowStepResumeSchema> & { jobId: string; actionId: string }

export type StepResumeOutcome = 'delivered' | 'stale_key' | 'job_missing' | `job_${string}`

export const counterStepResume = new Counter({
    name: 'cdp_hogflow_step_resume',
    help: 'Workflow step resumes by outcome.',
    labelNames: ['outcome'],
})

export function applyStepResumeToState(stateBuffer: Buffer, resume: StepResume): Buffer | null {
    try {
        const parsed = parseJSON(stateBuffer.toString('utf-8'))
        const currentAction = parsed.state?.currentAction
        if (currentAction?.id !== resume.actionId || currentAction.awaitingResume?.key !== resume.origin_key) {
            return null
        }
        parsed.state = {
            ...parsed.state,
            currentAction: {
                ...currentAction,
                resumeResult: {
                    key: resume.origin_key,
                    status: resume.status,
                    result: resume.result ?? undefined,
                },
            },
        }
        return Buffer.from(JSON.stringify(parsed))
    } catch (err) {
        logger.warn('Failed to parse state during step resume', { jobId: resume.jobId, err })
        return null
    }
}

export async function processStepResumes(
    pool: Pool,
    resumes: StepResume[],
    teamId?: number
): Promise<Map<string, StepResumeOutcome>> {
    const outcomes = new Map<string, StepResumeOutcome>()
    if (resumes.length === 0) {
        return outcomes
    }
    const byJob = new Map<string, StepResume[]>()
    for (const resume of resumes) {
        const pending = byJob.get(resume.jobId) ?? []
        pending.push(resume)
        byJob.set(resume.jobId, pending)
    }
    const client = await pool.connect()
    try {
        await client.query('BEGIN')
        const rows = await client.query(
            `SELECT id, status, state FROM cyclotron_jobs WHERE id = ANY($1::uuid[])${
                teamId === undefined ? '' : ' AND team_id = $2'
            } ORDER BY id FOR UPDATE`,
            teamId === undefined ? [[...byJob.keys()]] : [[...byJob.keys()], teamId]
        )
        const updates: { id: string; state: Buffer }[] = []
        for (const row of rows.rows) {
            const jobResumes = byJob.get(row.id)!
            byJob.delete(row.id)
            if (row.status !== 'available') {
                outcomes.set(row.id, `job_${row.status}`)
                continue
            }
            const state = row.state
                ? jobResumes.reduce<Buffer | null>(
                      (applied, resume) => applied ?? applyStepResumeToState(row.state, resume),
                      null
                  )
                : null
            if (!state) {
                outcomes.set(row.id, 'stale_key')
                continue
            }
            updates.push({ id: row.id, state })
        }
        for (const jobId of byJob.keys()) {
            outcomes.set(jobId, 'job_missing')
        }
        if (updates.length > 0) {
            const updated = await client.query(
                `UPDATE cyclotron_jobs cj
                 SET scheduled = NOW(), state = u.state
                 FROM (SELECT unnest($1::uuid[]) AS id, unnest($2::bytea[]) AS state) u
                 WHERE cj.id = u.id AND cj.status = 'available'
                 RETURNING cj.id`,
                [updates.map((update) => update.id), updates.map((update) => update.state)]
            )
            const written = new Set(updated.rows.map((row) => row.id))
            for (const update of updates) {
                outcomes.set(update.id, written.has(update.id) ? 'delivered' : 'job_missing')
            }
        }
        await client.query('COMMIT')
    } catch (err) {
        await client.query('ROLLBACK').catch(() => {})
        throw err
    } finally {
        client.release()
    }
    for (const outcome of outcomes.values()) {
        counterStepResume.labels({ outcome }).inc()
    }
    return outcomes
}
