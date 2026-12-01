import { Message } from 'node-rdkafka'
import { Counter, Gauge } from 'prom-client'
import { z } from 'zod'

import { KafkaProducer } from '~/common/kafka/producer'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { retryIfRetriable } from '~/common/utils/retries'
import { UUIDT } from '~/common/utils/utils'

export const COHORT_PARTITION_COUNT = 64

export const PRODUCER_VERSION_FORMAT = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{6}$/

export const VERSIONLESS = '-infinity'

const ALL_MARKERS = '-1'

const MARKER_RETENTION_DAYS = 30

const MAX_RUNS_PER_TICK = 10

const MAX_CANDIDATES_PER_TICK = 200

const FLOOR_PUBLISH_TIMEOUT_MS = 10_000

const ReconcileCompleteMarkerSchema = z.object({
    type: z.literal('reconcile_complete'),
    team_id: z.number(),
    cohort_id: z.number(),
    partition: z
        .number()
        .int()
        .min(0)
        .max(COHORT_PARTITION_COUNT - 1),
    run_id: z.guid(),
    last_updated: z.string().regex(PRODUCER_VERSION_FORMAT),
})

export type ReconcileCompleteMarker = z.infer<typeof ReconcileCompleteMarkerSchema>

const ReconcileWithheldMarkerSchema = z.object({
    type: z.literal('reconcile_withheld'),
})

const ReconcileMarkerSchema = z.discriminatedUnion('type', [
    ReconcileCompleteMarkerSchema,
    ReconcileWithheldMarkerSchema,
])

export type MembershipWatermarks = Record<number, number>

export type CohortMembershipSweepConfig = {
    COHORT_MEMBERSHIP_SWEEP_INTERVAL_MS: number
    COHORT_MEMBERSHIP_SWEEP_BATCH_SIZE: number
    COHORT_MEMBERSHIP_SWEEP_CLAIM_TIMEOUT_MS: number
    COHORT_MEMBERSHIP_SWEEP_ABANDON_AFTER_DAYS: number
}

export type SweepCycleResult = {
    swept: number
    rowsDeleted: number
    blocked: number
    abandoned: number
}

type ClaimableRun = {
    run_id: string
    cohort_id: string
    team_id: string
    membership_hwms: MembershipWatermarks | null
    membership_cluster: string | null
    membership_topic: string | null
    threshold: string | null
    frozen: boolean
    claim_token: string | null
}

function claimablePredicate(intervalParam: string): string {
    return `min_snapshot_version IS NOT NULL
                  AND (status = 'ready'
                       OR (status = 'sweeping' AND claimed_at < CURRENT_TIMESTAMP - ${intervalParam}::interval))`
}

const SWEEP_THRESHOLD = 'COALESCE(floor_threshold, LEAST(min_snapshot_version, min_marker_version))'

const CLAIMABLE_PROJECTION = `run_id, cohort_id, team_id, membership_hwms,
                       membership_cluster, membership_topic,
                       to_char(${SWEEP_THRESHOLD}, 'YYYY-MM-DD HH24:MI:SS.US') AS threshold,
                       floor_threshold IS NOT NULL AS frozen, claim_token`

const markersConsumed = new Counter({
    name: 'cdp_cohort_membership_markers_consumed',
    help: 'Reconcile completion markers read off the marker topic, by parse outcome',
    labelNames: ['outcome'],
})

const sweepsExecuted = new Counter({
    name: 'cdp_cohort_membership_sweeps_executed',
    help: 'Reconcile runs whose stale rows were swept',
})

const rowsSwept = new Counter({
    name: 'cdp_cohort_membership_rows_swept',
    help: 'Stale cohort_membership rows deleted by a sweep',
})

const sweepsGateBlocked = new Counter({
    name: 'cdp_cohort_membership_sweeps_gate_blocked',
    help: 'Sweep attempts held back because the membership consumer had not passed the snapshot',
})

const sweepsAbandoned = new Counter({
    name: 'cdp_cohort_membership_sweeps_abandoned',
    help: 'Reconcile runs given up on, by the state they were stuck in',
    labelNames: ['reason'],
})

const sweepCycles = new Counter({
    name: 'cdp_cohort_membership_sweep_cycles',
    help: 'Sweep cycles run, by outcome. A cycle that only ever errors sweeps nothing, silently',
    labelNames: ['status'],
})

const floorPublishes = new Counter({
    name: 'cdp_cohort_membership_floor_publishes',
    help: 'Sweep floors published to the membership topic, by outcome. A failed publish holds its run back from deleting',
    labelNames: ['outcome'],
})

const sweepGateWaitSeconds = new Gauge({
    name: 'cdp_cohort_membership_sweep_gate_wait_seconds',
    help: 'Time since the oldest gate-blocked run completed its marker set',
})

export class CohortMembershipSweeper {
    private running = false
    private stopping = false
    private loopPromise: Promise<void> | null = null
    private sleepResolve: (() => void) | null = null

    constructor(
        private config: CohortMembershipSweepConfig,
        private postgres: PostgresRouter,
        private kafka: {
            cluster: string
            topic: string
            captureMembershipWatermarks: () => Promise<MembershipWatermarks>
            refreshConsumerProgress: () => Promise<void>
            producer: Pick<KafkaProducer, 'produce'>
        }
    ) {}

    public parseMarkers(messages: Message[]): ReconcileCompleteMarker[] {
        const markers: ReconcileCompleteMarker[] = []

        for (const message of messages) {
            try {
                const value = message.value?.toString()
                if (!value) {
                    markersConsumed.inc({ outcome: 'skipped' })
                    continue
                }

                const parsed = ReconcileMarkerSchema.safeParse(parseJSON(value))
                if (!parsed.success) {
                    markersConsumed.inc({ outcome: 'skipped' })
                    logger.warn('Skipping unusable reconcile marker', {
                        errors: parsed.error.issues,
                    })
                    continue
                }
                if (parsed.data.type === 'reconcile_withheld') {
                    markersConsumed.inc({ outcome: 'withheld' })
                    continue
                }

                markersConsumed.inc({ outcome: 'parsed' })
                markers.push(parsed.data)
            } catch (error) {
                markersConsumed.inc({ outcome: 'skipped' })
                logger.warn('Skipping unparseable reconcile marker', { error })
            }
        }

        return markers
    }

    public async applyMarkers(markers: ReconcileCompleteMarker[]): Promise<void> {
        type FoldedMarkers = {
            runId: string
            cohortId: number
            teamId: number
            bits: bigint
            minVersion: string
            partitions: number[]
        }
        const folded = new Map<string, FoldedMarkers>()

        for (const marker of markers) {
            const key = `${marker.run_id}:${marker.cohort_id}`
            const existing = folded.get(key)

            if (!existing) {
                folded.set(key, {
                    runId: marker.run_id,
                    cohortId: marker.cohort_id,
                    teamId: marker.team_id,
                    bits: BigInt(1) << BigInt(marker.partition),
                    minVersion: marker.last_updated,
                    partitions: [marker.partition],
                })
                continue
            }

            existing.bits |= BigInt(1) << BigInt(marker.partition)
            existing.partitions.push(marker.partition)
            if (marker.last_updated < existing.minVersion) {
                existing.minVersion = marker.last_updated
            }
        }

        for (const entry of folded.values()) {
            const bits = BigInt.asIntN(64, entry.bits).toString()

            try {
                await retryIfRetriable(() =>
                    this.postgres.query(
                        PostgresUse.BEHAVIORAL_COHORTS_RW,
                        `
                            INSERT INTO cohort_membership_sweeps
                                (run_id, cohort_id, team_id, marker_bits, min_marker_version)
                            VALUES ($1, $2, $3, $4::bigint, $5::timestamp)
                            ON CONFLICT (run_id, cohort_id)
                            DO UPDATE SET
                                marker_bits = cohort_membership_sweeps.marker_bits | $4::bigint,
                                min_marker_version = LEAST(
                                    cohort_membership_sweeps.min_marker_version,
                                    EXCLUDED.min_marker_version
                                ),
                                updated_at = CURRENT_TIMESTAMP
                        `,
                        [entry.runId, entry.cohortId, entry.teamId, bits, entry.minVersion],
                        'applyCohortReconcileMarker'
                    )
                )
            } catch (error) {
                markersConsumed.inc({ outcome: 'apply_failed' }, entry.partitions.length)
                logger.error('Failed to apply reconcile markers', {
                    error: String(error),
                    run_id: entry.runId,
                    cohort_id: entry.cohortId,
                    partitions: entry.partitions,
                })
            }
        }
    }

    private async promoteMarkedRuns(): Promise<void> {
        const marked = await this.postgres.query<{ run_id: string; cohort_id: string; team_id: string }>(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                SELECT run_id, cohort_id, team_id FROM cohort_membership_sweeps
                WHERE status = 'collecting' AND marker_bits = ${ALL_MARKERS}
                LIMIT ${MAX_CANDIDATES_PER_TICK}
            `,
            undefined,
            'findMarkedCohortMembershipSweeps'
        )

        if (marked.rows.length === 0) {
            return
        }

        const watermarks = await this.kafka.captureMembershipWatermarks()

        for (const run of marked.rows) {
            await this.postgres.query(
                PostgresUse.BEHAVIORAL_COHORTS_RW,
                `
                    UPDATE cohort_membership_sweeps
                    SET status = 'ready', membership_hwms = $1::jsonb,
                        membership_cluster = $4, membership_topic = $5,
                        ready_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                    WHERE run_id = $2 AND cohort_id = $3
                      AND status = 'collecting' AND marker_bits = ${ALL_MARKERS}
                `,
                [JSON.stringify(watermarks), run.run_id, run.cohort_id, this.kafka.cluster, this.kafka.topic],
                'readyCohortMembershipSweep'
            )

            logger.info('Reconcile run is fully marked and ready to sweep', {
                run_id: run.run_id,
                cohort_id: run.cohort_id,
                team_id: run.team_id,
            })
        }
    }

    public async runOnce(): Promise<SweepCycleResult> {
        const result: SweepCycleResult = { swept: 0, rowsDeleted: 0, blocked: 0, abandoned: 0 }

        try {
            await this.promoteMarkedRuns()
        } catch (error) {
            sweepCycles.inc({ status: 'promote_error' })
            logger.error('Failed to promote fully-marked reconcile runs', { error: String(error) })
        }

        await this.kafka.refreshConsumerProgress()
        const progress = await this.readConsumerProgress()

        for (const run of await this.claimableRuns()) {
            if (this.stopping) {
                break
            }

            if (!run.frozen && !this.gateSatisfied(run, progress)) {
                result.blocked += 1
                sweepsGateBlocked.inc()
                continue
            }

            if (result.swept >= MAX_RUNS_PER_TICK) {
                break
            }

            const claimed = await this.claim(run)
            if (!claimed) {
                continue
            }

            const deleted = await this.sweep(claimed)
            if (deleted === null) {
                continue
            }

            result.rowsDeleted += deleted
            result.swept += 1
            sweepsExecuted.inc()
        }

        result.abandoned = await this.abandonStuckRuns()
        await this.collectGarbage()
        await this.recordGateWait()

        sweepCycles.inc({ status: 'ok' })
        return result
    }

    private async claimableRuns(): Promise<ClaimableRun[]> {
        const result = await this.postgres.query<ClaimableRun>(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                SELECT ${CLAIMABLE_PROJECTION}
                FROM cohort_membership_sweeps
                WHERE ${claimablePredicate('$1')}
                ORDER BY created_at
                LIMIT ${MAX_CANDIDATES_PER_TICK}
            `,
            [`${this.config.COHORT_MEMBERSHIP_SWEEP_CLAIM_TIMEOUT_MS} milliseconds`],
            'findClaimableCohortMembershipSweeps'
        )

        return result.rows
    }

    private async readConsumerProgress(): Promise<Map<number, number>> {
        const result = await this.postgres.query<{ partition: number; next_offset: string }>(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            'SELECT partition, next_offset FROM cohort_membership_consumer_progress WHERE cluster = $1 AND topic = $2',
            [this.kafka.cluster, this.kafka.topic],
            'readCohortMembershipProgress'
        )

        return new Map(result.rows.map((row) => [row.partition, Number(row.next_offset)]))
    }

    private gateSatisfied(run: ClaimableRun, progress: Map<number, number>): boolean {
        const watermarks = Object.entries(run.membership_hwms ?? {})

        if (watermarks.length === 0) {
            logger.warn('Refusing to sweep a run with no captured watermarks', {
                run_id: run.run_id,
                cohort_id: run.cohort_id,
            })
            return false
        }

        if (run.membership_cluster !== this.kafka.cluster || run.membership_topic !== this.kafka.topic) {
            logger.warn('Refusing to sweep a run whose watermarks came from another feed', {
                run_id: run.run_id,
                cohort_id: run.cohort_id,
                captured_cluster: run.membership_cluster,
                captured_topic: run.membership_topic,
                current_cluster: this.kafka.cluster,
                current_topic: this.kafka.topic,
            })
            return false
        }

        const blocked: number[] = []

        for (const [partition, highWatermark] of watermarks) {
            if (highWatermark <= 0) {
                continue
            }

            const applied = progress.get(Number(partition))
            if (applied === undefined || applied < highWatermark) {
                blocked.push(Number(partition))
            }
        }

        if (blocked.length > 0) {
            logger.info('Holding a cohort membership sweep until the consumer passes the snapshot', {
                run_id: run.run_id,
                cohort_id: run.cohort_id,
                blocked_partitions: blocked,
            })
            return false
        }

        return true
    }

    private async claim(run: ClaimableRun): Promise<ClaimableRun | null> {
        const claimToken = new UUIDT().toString()

        const result = await this.postgres.query<ClaimableRun>(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                UPDATE cohort_membership_sweeps
                SET status = 'sweeping', claimed_at = CURRENT_TIMESTAMP, claim_token = $4,
                    floor_threshold = ${SWEEP_THRESHOLD}, updated_at = CURRENT_TIMESTAMP
                WHERE run_id = $1 AND cohort_id = $2
                  AND ${claimablePredicate('$3')}
                RETURNING ${CLAIMABLE_PROJECTION}
            `,
            [
                run.run_id,
                run.cohort_id,
                `${this.config.COHORT_MEMBERSHIP_SWEEP_CLAIM_TIMEOUT_MS} milliseconds`,
                claimToken,
            ],
            'claimCohortMembershipSweep'
        )

        return result.rows[0] ?? null
    }

    private async sweep(run: ClaimableRun): Promise<number | null> {
        if (!run.threshold) {
            return await this.abandonThresholdless(run)
        }

        if (!(await this.publishFloor(run, run.threshold))) {
            await this.finishSweep(run, 0, false)
            return null
        }

        const { deleted, claimLost, interrupted } = await this.deleteStaleRowsInPages(run)
        rowsSwept.inc(deleted)
        if (claimLost) {
            return deleted
        }

        const finished = !interrupted && (await this.noRowsBelowThreshold(run))
        await this.finishSweep(run, deleted, finished)
        return deleted
    }

    private async abandonThresholdless(run: ClaimableRun): Promise<null> {
        logger.error('Refusing to sweep a run with no threshold', {
            run_id: run.run_id,
            cohort_id: run.cohort_id,
        })
        await this.postgres.query(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                UPDATE cohort_membership_sweeps
                SET status = 'abandoned', claimed_at = NULL, claim_token = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE run_id = $1 AND cohort_id = $2 AND status = 'sweeping' AND claim_token = $3
            `,
            [run.run_id, run.cohort_id, run.claim_token],
            'abandonThresholdlessCohortMembershipSweep'
        )
        sweepsAbandoned.inc({ reason: 'no_threshold' })
        return null
    }

    private async publishFloor(run: ClaimableRun, threshold: string): Promise<boolean> {
        const partitions = Object.keys(run.membership_hwms ?? {}).map(Number)
        const value = Buffer.from(
            JSON.stringify({
                type: 'sweep_floor',
                team_id: Number(run.team_id),
                cohort_id: Number(run.cohort_id),
                run_id: run.run_id,
                threshold,
                partitions: partitions.length,
            })
        )

        let timer: NodeJS.Timeout | undefined
        try {
            await Promise.race([
                Promise.all(
                    partitions.map((partition) =>
                        this.kafka.producer.produce({ topic: this.kafka.topic, partition, key: null, value })
                    )
                ),
                new Promise((_, reject) => {
                    timer = setTimeout(
                        () => reject(new Error(`Not every copy was acked within ${FLOOR_PUBLISH_TIMEOUT_MS} ms`)),
                        FLOOR_PUBLISH_TIMEOUT_MS
                    )
                }),
            ])
        } catch (error) {
            floorPublishes.inc({ outcome: 'failed' })
            logger.error('Failed to publish a sweep floor, deleting nothing', {
                error: String(error),
                run_id: run.run_id,
                cohort_id: run.cohort_id,
            })
            return false
        } finally {
            clearTimeout(timer)
        }

        floorPublishes.inc({ outcome: 'published' })
        return true
    }

    private async deleteStaleRowsInPages(
        run: ClaimableRun
    ): Promise<{ deleted: number; claimLost: boolean; interrupted: boolean }> {
        let deleted = 0
        let lastBatch = 0
        let cursorVersion: string = VERSIONLESS
        let cursorId = '0'

        do {
            const result = await this.postgres.query<{ version: string; id: string }>(
                PostgresUse.BEHAVIORAL_COHORTS_RW,
                `
                    WITH candidates AS (
                        SELECT id FROM cohort_membership
                        WHERE team_id = $1 AND cohort_id = $2
                          AND version < $3::timestamp
                          AND (version, id) > ($5::timestamp, $6::bigint)
                        ORDER BY version, id
                        LIMIT $4
                        FOR UPDATE SKIP LOCKED
                    )
                    DELETE FROM cohort_membership m
                    USING candidates c
                    WHERE m.id = c.id AND m.version < $3::timestamp
                    RETURNING COALESCE(
                        to_char(m.version, 'YYYY-MM-DD HH24:MI:SS.US'), '${VERSIONLESS}'
                    ) AS version, m.id
                `,
                [
                    run.team_id,
                    run.cohort_id,
                    run.threshold,
                    this.config.COHORT_MEMBERSHIP_SWEEP_BATCH_SIZE,
                    cursorVersion,
                    cursorId,
                ],
                'sweepCohortMembership'
            )

            lastBatch = result.rowCount ?? 0
            deleted += lastBatch

            for (const row of result.rows) {
                if (
                    row.version > cursorVersion ||
                    (row.version === cursorVersion && BigInt(row.id) > BigInt(cursorId))
                ) {
                    cursorVersion = row.version
                    cursorId = row.id
                }
            }

            if (lastBatch > 0) {
                const heartbeat = await this.postgres.query(
                    PostgresUse.BEHAVIORAL_COHORTS_RW,
                    `UPDATE cohort_membership_sweeps SET claimed_at = CURRENT_TIMESTAMP
                     WHERE run_id = $1 AND cohort_id = $2 AND status = 'sweeping' AND claim_token = $3`,
                    [run.run_id, run.cohort_id, run.claim_token],
                    'heartbeatCohortMembershipSweep'
                )

                if ((heartbeat.rowCount ?? 0) === 0) {
                    logger.warn('Lost the sweep claim mid-run, yielding to the new owner', {
                        run_id: run.run_id,
                        cohort_id: run.cohort_id,
                        rows: deleted,
                    })
                    return { deleted, claimLost: true, interrupted: false }
                }
            }
        } while (lastBatch > 0 && !this.stopping)

        return { deleted, claimLost: false, interrupted: this.stopping && lastBatch > 0 }
    }

    private async noRowsBelowThreshold(run: ClaimableRun): Promise<boolean> {
        const remaining = await this.postgres.query(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `SELECT 1 FROM cohort_membership
             WHERE team_id = $1 AND cohort_id = $2 AND version < $3::timestamp
             LIMIT 1`,
            [run.team_id, run.cohort_id, run.threshold],
            'checkCohortMembershipSweepComplete'
        )
        return remaining.rows.length === 0
    }

    private async finishSweep(run: ClaimableRun, deleted: number, finished: boolean): Promise<void> {
        await this.postgres.query(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                UPDATE cohort_membership_sweeps
                SET status = $1, swept_rows = COALESCE(swept_rows, 0) + $2,
                    claimed_at = NULL, claim_token = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE run_id = $3 AND cohort_id = $4 AND status = 'sweeping' AND claim_token = $5
            `,
            [finished ? 'swept' : 'ready', deleted, run.run_id, run.cohort_id, run.claim_token],
            'finishCohortMembershipSweep'
        )

        logger.info('Swept stale cohort membership rows', {
            run_id: run.run_id,
            cohort_id: run.cohort_id,
            team_id: run.team_id,
            rows: deleted,
            finished,
        })
    }

    private async abandonStuckRuns(): Promise<number> {
        const unmarked = await this.postgres.query(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                UPDATE cohort_membership_sweeps
                SET status = 'abandoned', updated_at = CURRENT_TIMESTAMP
                WHERE status = 'collecting'
                  AND marker_bits <> ${ALL_MARKERS}
                  AND updated_at < CURRENT_TIMESTAMP - $1::interval
            `,
            [`${this.config.COHORT_MEMBERSHIP_SWEEP_ABANDON_AFTER_DAYS} days`],
            'abandonUnmarkedCohortMembershipSweeps'
        )

        const unmarkedCount = unmarked.rowCount ?? 0
        if (unmarkedCount > 0) {
            sweepsAbandoned.inc({ reason: 'markers_incomplete' }, unmarkedCount)
            logger.warn('Abandoned reconcile runs that never completed their marker set', { count: unmarkedCount })
        }

        const unswept = await this.postgres.query(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                UPDATE cohort_membership_sweeps
                SET status = 'abandoned', claim_token = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE (status IN ('ready', 'sweeping')
                       OR (status = 'collecting' AND marker_bits = ${ALL_MARKERS}))
                  AND floor_threshold IS NULL
                  AND created_at < CURRENT_TIMESTAMP - INTERVAL '${MARKER_RETENTION_DAYS} days'
            `,
            undefined,
            'abandonUnsweptCohortMembershipSweeps'
        )

        const unsweptCount = unswept.rowCount ?? 0
        if (unsweptCount > 0) {
            sweepsAbandoned.inc({ reason: 'never_swept' }, unsweptCount)
            logger.warn('Abandoned fully-marked reconcile runs whose sweep never completed', {
                count: unsweptCount,
            })
        }

        return unmarkedCount + unsweptCount
    }

    private async collectGarbage(): Promise<void> {
        await this.postgres.query(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                DELETE FROM cohort_membership_sweeps
                WHERE status IN ('swept', 'abandoned')
                  AND updated_at < CURRENT_TIMESTAMP - INTERVAL '${MARKER_RETENTION_DAYS} days'
            `,
            undefined,
            'gcCohortMembershipSweeps'
        )

        await this.postgres.query(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                DELETE FROM cohort_membership_consumer_progress
                WHERE updated_at < CURRENT_TIMESTAMP - INTERVAL '${MARKER_RETENTION_DAYS} days'
            `,
            undefined,
            'gcCohortMembershipProgress'
        )
    }

    private async recordGateWait(): Promise<void> {
        const result = await this.postgres.query<{ wait_seconds: string | null }>(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                SELECT EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - MIN(ready_at)))::text AS wait_seconds
                FROM cohort_membership_sweeps WHERE status = 'ready'
            `,
            undefined,
            'measureCohortMembershipGateWait'
        )

        sweepGateWaitSeconds.set(Number(result.rows[0]?.wait_seconds ?? 0))
    }

    public start(): void {
        if (this.running) {
            return
        }

        this.running = true
        this.stopping = false
        this.loopPromise = this.sweepLoop()
        logger.info('CohortMembershipSweeper started', {
            intervalMs: this.config.COHORT_MEMBERSHIP_SWEEP_INTERVAL_MS,
        })
    }

    public async stop(): Promise<void> {
        this.stopping = true
        this.running = false
        this.sleepResolve?.()
        await this.loopPromise
        this.loopPromise = null
    }

    private async sweepLoop(): Promise<void> {
        while (this.running) {
            try {
                await this.runOnce()
            } catch (error) {
                sweepCycles.inc({ status: 'error' })
                logger.error('CohortMembershipSweeper cycle failed', { error: String(error) })
            }

            if (this.running) {
                let timer: NodeJS.Timeout | undefined
                await new Promise<void>((resolve) => {
                    this.sleepResolve = resolve
                    timer = setTimeout(resolve, this.config.COHORT_MEMBERSHIP_SWEEP_INTERVAL_MS)
                })
                clearTimeout(timer)
                this.sleepResolve = null
            }
        }
    }
}
