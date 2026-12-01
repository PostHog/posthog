import { DateTime } from 'luxon'
import { Pool } from 'pg'
import { Counter, Gauge } from 'prom-client'

import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'

import { CYCLOTRON_INVOCATION_JOB_QUEUES, CyclotronJobInvocationHogFlow } from '../../types'
import { HogInvocationResultsService } from '../monitoring/hog-invocation-results.service'
import { QUEUE_DEPTHS_SQL } from './due-rows-sql'
import { v2JobToInvocation } from './job-codec'
import { createCyclotronPool } from './pg-pool'
import { CYCLOTRON_COUNTER_MAX, CyclotronV2CleanupResult, CyclotronV2JanitorConfig } from './types'

export const JANITOR_POISON_PILL_ERROR_KIND = 'janitor_poison_pill'

const INVOCATION_QUEUE_NAMES: string[] = [...CYCLOTRON_INVOCATION_JOB_QUEUES]

const STALL_BACKOFF_FIRST_RETRY_SPREAD_MS = 5000

const janitorDeletedCounter = new Counter({
    name: 'cdp_cyclotron_v2_janitor_deleted',
    help: 'Number of terminal jobs cleaned up by the janitor',
    labelNames: ['status'],
})

const janitorStalledCounter = new Counter({
    name: 'cdp_cyclotron_v2_janitor_stalled',
    help: 'Number of stalled jobs reset by the janitor',
})

const janitorPoisonedCounter = new Counter({
    name: 'cdp_cyclotron_v2_janitor_poisoned',
    help: 'Number of poison pill jobs given up on (recorded as failed, replayable) by the janitor',
})

const janitorGiveUpSkippedCounter = new Counter({
    name: 'cdp_cyclotron_v2_janitor_give_up_skipped',
    help: 'Poison pills the janitor could not record a recovery row for, so kept (not deleted)',
})

const janitorWrapperDroppedCounter = new Counter({
    name: 'cdp_cyclotron_v2_janitor_wrapper_dropped',
    help: 'Poisoned wrapper/meta jobs dropped without a replay record (a wrapper is not a replayable invocation)',
})

const janitorRunCounter = new Counter({
    name: 'cdp_cyclotron_v2_janitor_runs',
    help: 'Number of janitor cleanup runs completed',
})

const conversionWatchersSweptCounter = new Counter({
    name: 'cdp_conversion_watchers_swept',
    help: 'Expired conversion watcher rows deleted. These are runs that reached the end of their attribution window without converting.',
})

const idempotencyKeysSweptCounter = new Counter({
    name: 'cdp_cyclotron_v2_idempotency_keys_swept',
    help: 'Expired idempotency key rows deleted by the janitor.',
})

const janitorLastSuccessGauge = new Gauge({
    name: 'cdp_cyclotron_v2_janitor_last_success_timestamp_seconds',
    help: 'Unix time of the last janitor cycle in which at least one cyclotron stage succeeded',
})

const queueDepthGauge = new Gauge({
    name: 'cdp_cyclotron_v2_queue_depth',
    help: 'Number of available jobs per queue',
    labelNames: ['queue'],
})

const queueOldestDueAgeGauge = new Gauge({
    name: 'cdp_cyclotron_v2_queue_oldest_due_age_ms',
    help: 'Milliseconds since the oldest available job per queue became due (its scheduled time). 0 when the queue has no due jobs.',
    labelNames: ['queue'],
})

interface PoisonRow {
    id: string
    team_id: number
    function_id: string | null
    queue_name: string
    priority: number
    scheduled: string
    created: string
    parent_run_id: string | null
    state: Buffer | null
    janitor_touch_count: number
}

export class CyclotronV2Janitor {
    private pool: Pool
    private intervalHandle: ReturnType<typeof setInterval> | null = null
    private tickInFlight = false
    private readonly seenQueues = new Set<string>()

    private readonly cleanupBatchSize: number
    private readonly cleanupIntervalMs: number
    private readonly stallTimeoutMs: number
    private readonly maxTouchCount: number
    private readonly cleanupGraceMs: number
    private readonly poisonRecoveryEnabled: boolean
    private readonly stallBackoffBaseMs: number
    private readonly stallBackoffMaxMs: number

    constructor(
        config: CyclotronV2JanitorConfig,
        private invocationResults?: HogInvocationResultsService
    ) {
        this.pool = createCyclotronPool('janitor', {
            connectionString: config.pool.dbUrl,
            max: config.pool.maxConnections ?? 5,
            idleTimeoutMillis: config.pool.idleTimeoutMs ?? 30000,
        })
        this.cleanupBatchSize = config.cleanupBatchSize ?? 10000
        this.cleanupIntervalMs = config.cleanupIntervalMs ?? 10000
        this.stallTimeoutMs = config.stallTimeoutMs ?? 30000
        this.maxTouchCount = config.maxTouchCount ?? 3
        this.cleanupGraceMs = config.cleanupGraceMs ?? 10000
        this.poisonRecoveryEnabled = config.poisonRecoveryEnabled ?? true
        const backoffBaseMs = config.stallBackoffBaseMs ?? 60000
        const backoffMaxMs = config.stallBackoffMaxMs ?? 600000
        this.stallBackoffBaseMs = backoffBaseMs > 0 ? backoffBaseMs : 0
        this.stallBackoffMaxMs = backoffMaxMs > 0 ? backoffMaxMs : 600000

        if (!this.poisonRecoveryEnabled) {
            logger.warn(
                'CyclotronV2Janitor poison-pill recovery DISABLED via CYCLOTRON_NODE_POISON_PILL_RECOVERY_ENABLED=false — reverting to legacy behavior: poison pills are marked failed with no replay record'
            )
        }
    }

    async start(): Promise<void> {
        const client = await this.pool.connect()
        client.release()

        this.intervalHandle = setInterval(() => void this.tick(), this.cleanupIntervalMs)
        await this.tick()
    }

    private async tick(): Promise<void> {
        if (this.tickInFlight) {
            return
        }
        this.tickInFlight = true
        try {
            await this.runOnce()
        } catch (err) {
            logger.error('CyclotronV2Janitor run error', { error: String(err) })
        } finally {
            this.tickInFlight = false
        }
    }

    async runOnce(): Promise<CyclotronV2CleanupResult> {
        await this.sweepExpiredConversionWatchers()
        await this.sweepExpiredIdempotencyKeys()

        let succeeded = 0
        const stage = async <T>(name: string, run: () => Promise<T>, fallback: T): Promise<T> => {
            try {
                const result = await run()
                succeeded++
                return result
            } catch (err) {
                logger.error('CyclotronV2Janitor stage failed', { stage: name, error: String(err) })
                captureException(err)
                return fallback
            }
        }

        const deletedCounts = await stage('cleanup', () => this.cleanupTerminalJobs(), {})
        const deleted = Object.values(deletedCounts).reduce((a, b) => a + b, 0)

        const poisonedIds = await stage<string[] | null>(
            'poison',
            () => (this.poisonRecoveryEnabled ? this.recordAndDeletePoisonPills() : this.failPoisonPills()),
            null
        )

        const stalled = await stage('stalled', () => this.resetStalledJobs(poisonedIds === null), 0)
        const depths = await stage('depths', () => this.measureQueueDepths(), new Map<string, number>())

        if (succeeded > 0) {
            janitorLastSuccessGauge.setToCurrentTime()
        }
        janitorRunCounter.inc()

        return { deleted, stalled, poisoned: poisonedIds?.length ?? 0, poisonedIds: poisonedIds ?? [], depths }
    }

    private async cleanupTerminalJobs(): Promise<Record<string, number>> {
        const cutoff = new Date(Date.now() - this.cleanupGraceMs)

        const result = await this.pool.query<{ status: string; count: string }>(
            `WITH to_delete AS (
                SELECT id
                FROM cyclotron_jobs
                WHERE status IN ('completed', 'failed', 'canceled')
                  AND last_transition < $1
                ORDER BY last_transition ASC
                LIMIT $2
                FOR UPDATE SKIP LOCKED
            )
            DELETE FROM cyclotron_jobs
            USING to_delete
            WHERE cyclotron_jobs.id = to_delete.id
            RETURNING cyclotron_jobs.status::text`,
            [cutoff, this.cleanupBatchSize]
        )

        let total = 0
        const counts: Record<string, number> = {}
        for (const row of result.rows) {
            counts[row.status] = (counts[row.status] ?? 0) + 1
            total++
        }

        for (const [status, count] of Object.entries(counts)) {
            janitorDeletedCounter.inc({ status }, count)
        }

        if (total > 0) {
            logger.info('CyclotronV2Janitor cleaned up terminal jobs', { counts, total })
        }

        return counts
    }

    private async failPoisonPills(): Promise<string[]> {
        const heartbeatCutoff = new Date(Date.now() - this.stallTimeoutMs)

        const result = await this.pool.query<{ id: string }>(
            `UPDATE cyclotron_jobs
             SET status = 'failed', lock_id = NULL, last_heartbeat = NULL,
                 last_transition = NOW(), transition_count = LEAST(transition_count + 1, ${CYCLOTRON_COUNTER_MAX})
             WHERE id IN (
                 SELECT id
                 FROM cyclotron_jobs
                 WHERE status = 'running'
                   AND COALESCE(last_heartbeat, $1) <= $1
                   AND janitor_touch_count >= $2
                 FOR UPDATE SKIP LOCKED
             )
             RETURNING id`,
            [heartbeatCutoff, this.maxTouchCount]
        )

        const ids = result.rows.map((r) => r.id)
        if (ids.length > 0) {
            janitorPoisonedCounter.inc(ids.length)
            logger.warn('CyclotronV2Janitor failed poison pill jobs (recovery disabled, no replay record)', {
                count: ids.length,
            })
        }
        return ids
    }

    private async recordAndDeletePoisonPills(): Promise<string[]> {
        const heartbeatCutoff = new Date(Date.now() - this.stallTimeoutMs)

        await this.dropWrapperPoisonPills(heartbeatCutoff)

        const result = await this.pool.query<PoisonRow>(
            `SELECT id, team_id, function_id, queue_name, priority, scheduled, created,
                    parent_run_id, state, janitor_touch_count
             FROM cyclotron_jobs
             WHERE status = 'running'
               AND COALESCE(last_heartbeat, $1) <= $1
               AND janitor_touch_count >= $2
               AND queue_name = ANY($4::text[])
             ORDER BY last_transition ASC
             LIMIT $3
             FOR UPDATE SKIP LOCKED`,
            [heartbeatCutoff, this.maxTouchCount, this.cleanupBatchSize, INVOCATION_QUEUE_NAMES]
        )

        if (result.rows.length === 0) {
            return []
        }

        if (!this.invocationResults) {
            janitorGiveUpSkippedCounter.inc(result.rows.length)
            logger.warn('CyclotronV2Janitor cannot record poison pill recovery (no results service), keeping jobs', {
                count: result.rows.length,
            })
            return []
        }

        const recordedIds: string[] = []
        let skipped = 0
        for (const row of result.rows) {
            const invocation = this.poisonRowToInvocation(row)
            const ok = await this.invocationResults.recordTerminalFailureDurably(invocation, {
                error: `poison pill: stalled and reset ${row.janitor_touch_count} times without completing`,
                errorKind: JANITOR_POISON_PILL_ERROR_KIND,
            })
            if (ok) {
                recordedIds.push(row.id)
            } else {
                skipped++
            }
        }

        if (skipped > 0) {
            janitorGiveUpSkippedCounter.inc(skipped)
            logger.warn('CyclotronV2Janitor kept poison pills it could not durably record', { count: skipped })
        }

        if (recordedIds.length === 0) {
            return []
        }

        const deleted = await this.pool.query<{ id: string }>(
            `DELETE FROM cyclotron_jobs
             WHERE id = ANY($1::uuid[])
               AND status = 'running'
               AND COALESCE(last_heartbeat, $2) <= $2
               AND janitor_touch_count >= $3
             RETURNING id`,
            [recordedIds, heartbeatCutoff, this.maxTouchCount]
        )
        const deletedIds = deleted.rows.map((r) => r.id)

        if (deletedIds.length > 0) {
            janitorPoisonedCounter.inc(deletedIds.length)
            logger.warn('CyclotronV2Janitor gave up on poison pill jobs (recorded as failed, replayable)', {
                count: deletedIds.length,
                ids: deletedIds,
            })
        }

        return deletedIds
    }

    private async dropWrapperPoisonPills(heartbeatCutoff: Date): Promise<number> {
        const deleted = await this.pool.query<{ id: string }>(
            `DELETE FROM cyclotron_jobs
             WHERE id IN (
                 SELECT id FROM cyclotron_jobs
                 WHERE status = 'running'
                   AND queue_name <> ALL($1::text[])
                   AND COALESCE(last_heartbeat, $2) <= $2
                   AND janitor_touch_count >= $3
                 ORDER BY last_transition ASC
                 LIMIT $4
                 FOR UPDATE SKIP LOCKED
             )
             RETURNING id`,
            [INVOCATION_QUEUE_NAMES, heartbeatCutoff, this.maxTouchCount, this.cleanupBatchSize]
        )
        const count = deleted.rows.length
        if (count > 0) {
            janitorWrapperDroppedCounter.inc(count)
            logger.warn('CyclotronV2Janitor dropped poisoned wrapper jobs (no replay record — meta-job)', {
                count,
                ids: deleted.rows.map((r) => r.id),
            })
        }
        return count
    }

    private poisonRowToInvocation(row: PoisonRow): CyclotronJobInvocationHogFlow {
        const invocation = v2JobToInvocation({
            id: row.id,
            teamId: row.team_id,
            functionId: row.function_id,
            queueName: row.queue_name,
            priority: row.priority,
            scheduled: DateTime.fromISO(row.scheduled, { zone: 'utc' }),
            created: DateTime.fromISO(row.created, { zone: 'utc' }),
            parentRunId: row.parent_run_id,
            state: row.state,
            cancelRequestedAt: null,
            pendingWake: null,
        })
        return { ...invocation, hogFlow: { id: invocation.functionId } } as CyclotronJobInvocationHogFlow
    }

    private async resetStalledJobs(skipPoisonPills: boolean): Promise<number> {
        const heartbeatCutoff = new Date(Date.now() - this.stallTimeoutMs)

        const backoffEnabled = this.stallBackoffBaseMs > 0
        const backoffClause = backoffEnabled
            ? `, scheduled = NOW() + (
                   $4::float8 * random()
                   + LEAST($2::float8 * (POWER(2, janitor_touch_count) - 1), $3::float8) * (0.5 + 0.5 * random())
               ) * INTERVAL '1 millisecond'`
            : ''
        const params: (Date | number)[] = backoffEnabled
            ? [heartbeatCutoff, this.stallBackoffBaseMs, this.stallBackoffMaxMs, STALL_BACKOFF_FIRST_RETRY_SPREAD_MS]
            : [heartbeatCutoff]
        const poisonClause = skipPoisonPills ? `AND janitor_touch_count < $${params.push(this.maxTouchCount)}` : ''

        const result = await this.pool.query(
            `WITH stalled AS (
                SELECT id
                FROM cyclotron_jobs
                WHERE status = 'running'
                  AND COALESCE(last_heartbeat, $1) <= $1
                  ${poisonClause}
                FOR UPDATE SKIP LOCKED
            )
            UPDATE cyclotron_jobs
            SET status = 'available', lock_id = NULL, last_heartbeat = NULL,
                janitor_touch_count = LEAST(janitor_touch_count + 1, ${CYCLOTRON_COUNTER_MAX})${backoffClause}
            FROM stalled
            WHERE cyclotron_jobs.id = stalled.id`,
            params
        )

        const count = result.rowCount ?? 0
        if (count > 0) {
            janitorStalledCounter.inc(count)
            logger.info('CyclotronV2Janitor reset stalled jobs', { count })
        }

        return count
    }

    sweepExpiredConversionWatchers(): Promise<number> {
        return this.sweepExpiredRows('conversion_watchers', conversionWatchersSweptCounter, '', 300)
    }

    sweepExpiredIdempotencyKeys(): Promise<number> {
        return this.sweepExpiredRows(
            'cyclotron_idempotency_keys',
            idempotencyKeysSweptCounter,
            'AND NOT EXISTS (SELECT 1 FROM cyclotron_jobs WHERE cyclotron_jobs.id = cyclotron_idempotency_keys.id)'
        )
    }

    private async sweepExpiredRows(
        table: 'conversion_watchers' | 'cyclotron_idempotency_keys',
        sweptCounter: Counter,
        keepCondition = '',
        graceSeconds = 0
    ): Promise<number> {
        try {
            const result = await this.pool.query(
                `DELETE FROM ${table}
                 WHERE id IN (
                     SELECT id FROM ${table}
                     WHERE expires_at <= NOW() - make_interval(secs => $2) ${keepCondition}
                     LIMIT $1
                     FOR UPDATE SKIP LOCKED
                 )
                 AND expires_at <= NOW() - make_interval(secs => $2)`,
                [this.cleanupBatchSize, graceSeconds]
            )
            const deleted = result.rowCount ?? 0
            if (deleted > 0) {
                sweptCounter.inc(deleted)
                logger.info('CyclotronV2Janitor swept expired rows', { table, count: deleted })
            }
            return deleted
        } catch (err) {
            logger.error('CyclotronV2Janitor sweep failed', { table, error: String(err) })
            captureException(err)
            return 0
        }
    }

    async measureQueueDepths(): Promise<Map<string, number>> {
        const result = await this.pool.query<{ queue_name: string; count: string; oldest_due_age_ms: number }>(
            QUEUE_DEPTHS_SQL
        )

        const depths = new Map<string, number>()
        for (const row of result.rows) {
            const count = parseInt(row.count, 10)
            depths.set(row.queue_name, count)
            this.seenQueues.add(row.queue_name)
            queueDepthGauge.labels({ queue: row.queue_name }).set(count)
            queueOldestDueAgeGauge.labels({ queue: row.queue_name }).set(row.oldest_due_age_ms)
        }

        for (const queue of this.seenQueues) {
            if (!depths.has(queue)) {
                queueDepthGauge.labels({ queue }).set(0)
                queueOldestDueAgeGauge.labels({ queue }).set(0)
            }
        }

        return depths
    }

    isRunning(): boolean {
        return this.intervalHandle !== null
    }

    async stop(): Promise<void> {
        if (this.intervalHandle) {
            clearInterval(this.intervalHandle)
            this.intervalHandle = null
        }
        await this.pool.end()
    }
}
