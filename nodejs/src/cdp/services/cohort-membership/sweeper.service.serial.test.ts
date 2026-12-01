import { Message } from 'node-rdkafka'
import { register } from 'prom-client'

import { defaultConfig } from '~/common/config/config'
import { KAFKA_COHORT_RECONCILE_MARKERS } from '~/common/config/kafka-topics'
import { ProducerMessage } from '~/common/kafka/producer'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { UUIDT } from '~/common/utils/utils'

import { resetBehavioralCohortsDatabase } from '../../../../tests/helpers/sql'
import {
    COHORT_PARTITION_COUNT,
    CohortMembershipSweepConfig,
    CohortMembershipSweeper,
    MembershipWatermarks,
} from './sweeper.service'

jest.setTimeout(30_000)

describe('CohortMembershipSweeper', () => {
    const TEAM_ID = 4242
    const COHORT_ID = 91204
    const MARKER_VERSION = '2026-05-26 12:30:00.000000'
    const THRESHOLD = '2026-05-26 12:00:00.123456'
    const BELOW_THRESHOLD = '2026-05-26 11:00:00.000000'
    const ABOVE_THRESHOLD = '2026-05-26 13:00:00.000000'
    const UNVERSIONED = '-infinity'

    const config: CohortMembershipSweepConfig = {
        COHORT_MEMBERSHIP_SWEEP_INTERVAL_MS: 60000,
        COHORT_MEMBERSHIP_SWEEP_BATCH_SIZE: 2,
        COHORT_MEMBERSHIP_SWEEP_CLAIM_TIMEOUT_MS: 300000,
        COHORT_MEMBERSHIP_SWEEP_ABANDON_AFTER_DAYS: 3,
    }

    const CLUSTER = 'test-cluster'
    const TOPIC = 'cohort_membership_changed'

    let postgres: PostgresRouter
    let sweeper: CohortMembershipSweeper
    let watermarks: MembershipWatermarks
    let captureFailure: Error | null
    let produced: ProducerMessage[]
    let unknownPartitions: number[]
    let runId: string

    beforeEach(async () => {
        postgres = new PostgresRouter(defaultConfig)
        await resetBehavioralCohortsDatabase(postgres)
        watermarks = { 0: 10 }
        captureFailure = null
        produced = []
        unknownPartitions = []
        runId = new UUIDT().toString()
        sweeper = new CohortMembershipSweeper(config, postgres, {
            cluster: CLUSTER,
            topic: TOPIC,
            captureMembershipWatermarks: () =>
                captureFailure ? Promise.reject(captureFailure) : Promise.resolve(watermarks),
            refreshConsumerProgress: () => Promise.resolve(),
            producer: {
                produce: (message) => {
                    if (unknownPartitions.includes(message.partition!)) {
                        return Promise.reject(new Error('Local: Unknown partition'))
                    }
                    produced.push(message)
                    return Promise.resolve()
                },
            },
        })
    })

    afterEach(async () => {
        await postgres.end()
    })

    const markerMessage = (partition: number, overrides: Record<string, unknown> = {}): Message => ({
        value: Buffer.from(
            JSON.stringify({
                type: 'reconcile_complete',
                team_id: TEAM_ID,
                cohort_id: COHORT_ID,
                partition,
                run_id: runId,
                last_updated: MARKER_VERSION,
                ...overrides,
            })
        ),
        topic: KAFKA_COHORT_RECONCILE_MARKERS,
        partition: 0,
        offset: partition,
        timestamp: 0,
        size: 0,
        key: null,
    })

    const query = async <T>(sql: string, values?: any[]): Promise<T[]> => {
        const result = await postgres.query(PostgresUse.BEHAVIORAL_COHORTS_RW, sql, values, 'test')
        return result.rows as T[]
    }

    const readSweep = async (): Promise<Record<string, any>> => {
        const rows = await query<Record<string, any>>(
            `SELECT marker_bits, status, swept_rows, membership_hwms, membership_cluster, membership_topic,
                    to_char(min_marker_version, 'YYYY-MM-DD HH24:MI:SS.US') AS min_marker_version
             FROM cohort_membership_sweeps WHERE run_id = $1 AND cohort_id = $2`,
            [runId, COHORT_ID]
        )
        return rows[0]
    }

    const insertMembership = async (teamId: number, cohortId: number, version: string): Promise<string> => {
        const personId = new UUIDT().toString()
        await query(
            `INSERT INTO cohort_membership (team_id, cohort_id, person_id, in_cohort, version)
             VALUES ($1, $2, $3, true, $4::timestamp)`,
            [teamId, cohortId, personId, version]
        )
        return personId
    }

    const survivingPersonIds = async (): Promise<string[]> => {
        const rows = await query<{ person_id: string }>('SELECT person_id FROM cohort_membership ORDER BY person_id')
        return rows.map((row) => row.person_id)
    }

    const readyRun = async (run = runId, cohortId = COHORT_ID): Promise<void> => {
        await query(
            `INSERT INTO cohort_membership_sweeps
                (run_id, cohort_id, team_id, marker_bits, min_marker_version, min_snapshot_version,
                 membership_hwms, membership_cluster, membership_topic, status, ready_at)
             VALUES ($1, $2, $3, -1, $4::timestamp, $5::timestamp, $6::jsonb, $7, $8, 'ready',
                     CURRENT_TIMESTAMP)`,
            [run, cohortId, TEAM_ID, MARKER_VERSION, THRESHOLD, JSON.stringify(watermarks), CLUSTER, TOPIC]
        )
    }

    const insertProgress = async (partition: number, nextOffset: number): Promise<void> => {
        await query(
            `INSERT INTO cohort_membership_consumer_progress (cluster, topic, partition, next_offset)
             VALUES ($1, $2, $3, $4)`,
            [CLUSTER, TOPIC, partition, nextOffset]
        )
    }

    const openGate = async (): Promise<void> => {
        for (const [partition, highWatermark] of Object.entries(watermarks)) {
            await insertProgress(Number(partition), highWatermark)
        }
    }

    const afterEachDeletePage = (onPage: (page: number) => Promise<void> | void): void => {
        const realQuery = postgres.query.bind(postgres)
        let pages = 0
        postgres.query = (async (...args: any[]) => {
            const result = await (realQuery as any)(...args)
            if (args[3] === 'sweepCohortMembership') {
                await onPage(++pages)
            }
            return result
        }) as typeof postgres.query
    }

    it('should skip unusable markers instead of failing the batch', () => {
        const messages: Message[] = [
            markerMessage(0),
            { ...markerMessage(1), value: Buffer.from('not json') },
            markerMessage(2, { type: 'some_future_control_message' }),
            { ...markerMessage(3), value: null },
            markerMessage(4, { partition: COHORT_PARTITION_COUNT }),
            markerMessage(5, { run_id: 'not-a-uuid' }),
        ]

        const markers = sweeper.parseMarkers(messages)

        expect(markers.map((marker) => marker.partition)).toEqual([0])
    })

    it('should count a withheld marker without warning, since it is an outcome and not a bad message', async () => {
        const withheldCount = async (): Promise<number> =>
            (await register.getSingleMetric('cdp_cohort_membership_markers_consumed')?.get())?.values.find(
                (value) => value.labels.outcome === 'withheld'
            )?.value ?? 0
        const before = await withheldCount()
        const warn = jest.spyOn(logger, 'warn')
        try {
            const markers = sweeper.parseMarkers([
                markerMessage(0),
                markerMessage(1, { type: 'reconcile_withheld', reason: 'partial_coverage', covered_since_ms: 1 }),
            ])

            expect(markers.map((marker) => marker.partition)).toEqual([0])
            expect(warn).not.toHaveBeenCalled()
            expect((await withheldCount()) - before).toBe(1)
        } finally {
            warn.mockRestore()
        }
    })

    it('should union marker bits and turn the run claimable only once the set is complete', async () => {
        const partitions = Array.from({ length: COHORT_PARTITION_COUNT }, (_, partition) => partition)

        await sweeper.applyMarkers(sweeper.parseMarkers(partitions.slice(0, -1).map((p) => markerMessage(p))))

        expect(await readSweep()).toMatchObject({ status: 'collecting', membership_hwms: null })

        await sweeper.applyMarkers(sweeper.parseMarkers([markerMessage(5), markerMessage(5)]))

        expect(await readSweep()).toMatchObject({ status: 'collecting' })

        await sweeper.runOnce()

        expect(await readSweep()).toMatchObject({ status: 'collecting', membership_hwms: null })

        watermarks = { 0: 10, 3: 4 }
        await sweeper.applyMarkers(
            sweeper.parseMarkers([markerMessage(COHORT_PARTITION_COUNT - 1, { last_updated: ABOVE_THRESHOLD })])
        )

        expect(await readSweep()).toMatchObject({ marker_bits: '-1', status: 'collecting', membership_hwms: null })

        await sweeper.runOnce()

        expect(await readSweep()).toMatchObject({
            marker_bits: '-1',
            status: 'ready',
            membership_hwms: { 0: 10, 3: 4 },
            membership_cluster: CLUSTER,
            membership_topic: TOPIC,
            min_marker_version: MARKER_VERSION,
        })
    })

    it('should hold the sweep until consumer progress passes every captured watermark', async () => {
        watermarks = { 0: 10, 3: 4, 5: 0 }
        await readyRun()
        const stale = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)

        expect(await sweeper.runOnce()).toMatchObject({ swept: 0, blocked: 1 })
        expect(await survivingPersonIds()).toEqual([stale])

        await insertProgress(0, 9)
        await insertProgress(3, 4)

        expect(await sweeper.runOnce()).toMatchObject({ swept: 0, blocked: 1 })
        expect(await survivingPersonIds()).toEqual([stale])

        await query(`UPDATE cohort_membership_consumer_progress SET next_offset = 10 WHERE partition = 0`)

        expect(await sweeper.runOnce()).toMatchObject({ swept: 1, rowsDeleted: 1, blocked: 0 })
        expect(await survivingPersonIds()).toEqual([])
    })

    it('should delete only this cohort rows older than the run, and stop after one sweep', async () => {
        await readyRun()
        await openGate()

        const stale1 = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        const stale2 = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        const stale3 = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        const preFeature = await insertMembership(TEAM_ID, COHORT_ID, UNVERSIONED)
        const justBelow = await insertMembership(TEAM_ID, COHORT_ID, '2026-05-26 12:00:00.123455')
        const asserted = await insertMembership(TEAM_ID, COHORT_ID, THRESHOLD)
        const liveChange = await insertMembership(TEAM_ID, COHORT_ID, ABOVE_THRESHOLD)
        const otherCohort = await insertMembership(TEAM_ID, COHORT_ID + 1, BELOW_THRESHOLD)
        const otherTeam = await insertMembership(TEAM_ID + 1, COHORT_ID, BELOW_THRESHOLD)

        expect(await sweeper.runOnce()).toMatchObject({ swept: 1, rowsDeleted: 5 })

        const surviving = await survivingPersonIds()
        expect(surviving).toEqual([asserted, liveChange, otherCohort, otherTeam].sort((a, b) => a.localeCompare(b)))
        expect(surviving).not.toEqual(expect.arrayContaining([stale1, stale2, stale3, preFeature, justBelow]))
        expect(await readSweep()).toMatchObject({ status: 'swept', swept_rows: '5' })

        expect(await sweeper.runOnce()).toMatchObject({ swept: 0, rowsDeleted: 0 })
    })

    const producedFloors = (): Record<string, unknown>[] =>
        produced.map((message) => ({
            topic: message.topic,
            partition: message.partition,
            floor: parseJSON(String(message.value)),
        }))

    it('should publish the floor to every captured partition before the first delete', async () => {
        watermarks = { 0: 10, 1: 0, 2: 7 }
        await readyRun()
        await openGate()
        const stale = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)

        let producedByFirstDelete: number | undefined
        afterEachDeletePage((page) => {
            if (page === 1) {
                producedByFirstDelete = produced.length
            }
        })

        expect(await sweeper.runOnce()).toMatchObject({ swept: 1, rowsDeleted: 1 })
        expect(await survivingPersonIds()).not.toContain(stale)
        expect(producedByFirstDelete).toBe(3)
        expect(producedFloors()).toEqual(
            [0, 1, 2].map((partition) => ({
                topic: TOPIC,
                partition,
                floor: {
                    type: 'sweep_floor',
                    team_id: TEAM_ID,
                    cohort_id: COHORT_ID,
                    run_id: runId,
                    threshold: THRESHOLD,
                    partitions: 3,
                },
            }))
        )
    })

    it('should delete nothing when the floor fails to publish, sweep the runs behind it, and publish the same floor on the next claim', async () => {
        watermarks = { 0: 10, 1: 4 }
        await readyRun()
        await openGate()
        watermarks = { 0: 10 }
        await readyRun(new UUIDT().toString(), COHORT_ID + 1)
        const stale = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        await insertMembership(TEAM_ID, COHORT_ID + 1, BELOW_THRESHOLD)

        unknownPartitions = [1]

        expect(await sweeper.runOnce()).toMatchObject({ swept: 1, rowsDeleted: 1 })
        expect(await survivingPersonIds()).toEqual([stale])
        expect(await readSweep()).toMatchObject({ status: 'ready' })

        await query(`UPDATE cohort_membership_sweeps SET min_snapshot_version = $2::timestamp WHERE run_id = $1`, [
            runId,
            '2026-05-26 10:00:00.000000',
        ])
        unknownPartitions = []

        expect(await sweeper.runOnce()).toMatchObject({ swept: 1, rowsDeleted: 1 })
        expect(await survivingPersonIds()).toEqual([])
        expect(producedFloors()).toContainEqual(
            expect.objectContaining({
                partition: 1,
                floor: expect.objectContaining({ run_id: runId, threshold: THRESHOLD }),
            })
        )
    })

    it.each([
        ['it never observed the snapshot it is supposed to have asserted', 'min_snapshot_version = NULL', 'ready'],
        ['its watermark capture came back empty', `membership_hwms = '{}'::jsonb`, 'ready'],
        ['its watermarks came from another cluster', `membership_cluster = 'moved-cluster'`, 'ready'],
        ['its watermarks came from another topic', `membership_topic = 'moved_topic'`, 'ready'],
        ['its snapshot carried a change with no usable version', `min_snapshot_version = '-infinity'`, 'abandoned'],
    ])('should refuse to sweep a run when %s', async (_label, damage, status) => {
        watermarks = { 0: 10 }
        await readyRun()
        await insertProgress(0, 10)
        await query(`UPDATE cohort_membership_sweeps SET ${damage} WHERE run_id = $1`, [runId])

        const live = await insertMembership(TEAM_ID, COHORT_ID, ABOVE_THRESHOLD)
        const stale = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)

        expect(await sweeper.runOnce()).toMatchObject({ swept: 0, rowsDeleted: 0 })
        expect(await survivingPersonIds()).toEqual([live, stale].sort((a, b) => a.localeCompare(b)))
        expect(produced).toEqual([])
        expect(await readSweep()).toMatchObject({ status })
    })

    it('should reclaim a sweep whose pod died mid-run, even after the feed moved', async () => {
        await readyRun()
        await openGate()
        const stale = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        await query(
            `UPDATE cohort_membership_sweeps
             SET status = 'sweeping', claimed_at = CURRENT_TIMESTAMP - INTERVAL '1 hour',
                 floor_threshold = $2::timestamp, membership_cluster = 'moved-cluster'
             WHERE run_id = $1`,
            [runId, THRESHOLD]
        )

        expect(await sweeper.runOnce()).toMatchObject({ swept: 1, rowsDeleted: 1 })
        expect(await survivingPersonIds()).not.toContain(stale)
    })

    it('should yield a sweep whose claim was taken over mid-run', async () => {
        await readyRun()
        await openGate()
        await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        const unreached = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)

        const newOwnerToken = new UUIDT().toString()
        afterEachDeletePage(async (page) => {
            if (page === 1) {
                await query('UPDATE cohort_membership_sweeps SET claim_token = $1 WHERE run_id = $2', [
                    newOwnerToken,
                    runId,
                ])
            }
        })

        expect(await sweeper.runOnce()).toMatchObject({ rowsDeleted: 2 })
        expect(await survivingPersonIds()).toEqual([unreached])
        expect(await readSweep()).toMatchObject({ status: 'sweeping', swept_rows: null })
    })

    it('should send an interrupted sweep back to ready instead of retiring it', async () => {
        await readyRun()
        await openGate()
        await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)
        const unreached = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)

        afterEachDeletePage(() => {
            sweeper['stopping'] = true
        })

        expect(await sweeper.runOnce()).toMatchObject({ rowsDeleted: 2 })
        expect(await survivingPersonIds()).toEqual([unreached])
        expect(await readSweep()).toMatchObject({ status: 'ready', swept_rows: '2' })
    })

    it('should send a sweep whose rows were lock-skipped back to ready instead of retiring it', async () => {
        await readyRun()
        await openGate()
        const locked = await insertMembership(TEAM_ID, COHORT_ID, BELOW_THRESHOLD)

        await postgres.transaction(PostgresUse.BEHAVIORAL_COHORTS_RW, 'holdRowLock', async (tx) => {
            await postgres.query(
                tx,
                'SELECT id FROM cohort_membership WHERE person_id = $1 FOR UPDATE',
                [locked],
                'lockStaleRow'
            )
            expect(await sweeper.runOnce()).toMatchObject({ swept: 1, rowsDeleted: 0 })
        })

        expect(await survivingPersonIds()).toEqual([locked])
        expect(await readSweep()).toMatchObject({ status: 'ready', swept_rows: '0' })

        expect(await sweeper.runOnce()).toMatchObject({ swept: 1, rowsDeleted: 1 })
        expect(await survivingPersonIds()).toEqual([])
        expect(await readSweep()).toMatchObject({ status: 'swept', swept_rows: '1' })
    })

    it('should abandon unproven and expired runs and collect aged garbage, sparing proven runs, even while watermark capture fails', async () => {
        await query(
            `INSERT INTO cohort_membership_sweeps (run_id, cohort_id, team_id, marker_bits, created_at, updated_at)
             VALUES ($1, $2, $3, 7, CURRENT_TIMESTAMP - INTERVAL '30 days',
                     CURRENT_TIMESTAMP - INTERVAL '30 days')`,
            [runId, COHORT_ID, TEAM_ID]
        )

        const blockedRunId = new UUIDT().toString()
        await query(
            `INSERT INTO cohort_membership_sweeps
                (run_id, cohort_id, team_id, marker_bits, min_marker_version, min_snapshot_version,
                 membership_hwms, status, ready_at, created_at, updated_at)
             VALUES ($1, $2, $3, -1, $4::timestamp, $5::timestamp, $6::jsonb, 'ready',
                     CURRENT_TIMESTAMP - INTERVAL '5 days', CURRENT_TIMESTAMP - INTERVAL '5 days',
                     CURRENT_TIMESTAMP - INTERVAL '5 days')`,
            [blockedRunId, COHORT_ID + 1, TEAM_ID, MARKER_VERSION, THRESHOLD, JSON.stringify({ 0: 10 })]
        )

        const unpromotedRunId = new UUIDT().toString()
        await query(
            `INSERT INTO cohort_membership_sweeps (run_id, cohort_id, team_id, marker_bits, created_at, updated_at)
             VALUES ($1, $2, $3, -1, CURRENT_TIMESTAMP - INTERVAL '5 days',
                     CURRENT_TIMESTAMP - INTERVAL '5 days')`,
            [unpromotedRunId, COHORT_ID + 2, TEAM_ID]
        )
        const expiredRunId = new UUIDT().toString()
        await query(
            `INSERT INTO cohort_membership_sweeps (run_id, cohort_id, team_id, marker_bits, created_at, updated_at)
             VALUES ($1, $2, $3, -1, CURRENT_TIMESTAMP - INTERVAL '31 days',
                     CURRENT_TIMESTAMP - INTERVAL '31 days')`,
            [expiredRunId, COHORT_ID + 3, TEAM_ID]
        )
        const flooredRunId = new UUIDT().toString()
        await query(
            `INSERT INTO cohort_membership_sweeps
                (run_id, cohort_id, team_id, marker_bits, min_marker_version, min_snapshot_version,
                 floor_threshold, membership_hwms, status, ready_at, claimed_at, created_at, updated_at)
             VALUES ($1, $2, $3, -1, $4::timestamp, $5::timestamp, $5::timestamp, $6::jsonb, 'sweeping',
                     CURRENT_TIMESTAMP - INTERVAL '31 days', CURRENT_TIMESTAMP,
                     CURRENT_TIMESTAMP - INTERVAL '31 days', CURRENT_TIMESTAMP - INTERVAL '31 days')`,
            [flooredRunId, COHORT_ID + 5, TEAM_ID, MARKER_VERSION, THRESHOLD, JSON.stringify({ 0: 10 })]
        )

        const gcRunId = new UUIDT().toString()
        await query(
            `INSERT INTO cohort_membership_sweeps
                (run_id, cohort_id, team_id, marker_bits, status, created_at, updated_at)
             VALUES ($1, $2, $3, -1, 'swept', CURRENT_TIMESTAMP - INTERVAL '31 days',
                     CURRENT_TIMESTAMP - INTERVAL '31 days')`,
            [gcRunId, COHORT_ID + 4, TEAM_ID]
        )
        await insertProgress(0, 5)
        await query(
            `INSERT INTO cohort_membership_consumer_progress (cluster, topic, partition, next_offset, updated_at)
             VALUES ($1, $2, 1, 5, CURRENT_TIMESTAMP - INTERVAL '31 days')`,
            [CLUSTER, TOPIC]
        )

        captureFailure = new Error('kafka down')

        expect(await sweeper.runOnce()).toMatchObject({ abandoned: 2 })
        expect(await readSweep()).toMatchObject({ status: 'abandoned' })

        expect(await query('SELECT 1 FROM cohort_membership_sweeps WHERE run_id = $1', [gcRunId])).toEqual([])
        expect(
            (await query<{ partition: number }>('SELECT partition FROM cohort_membership_consumer_progress')).map(
                (row) => row.partition
            )
        ).toEqual([0])

        const statuses = Object.fromEntries(
            (
                await query<{ run_id: string; status: string }>(
                    'SELECT run_id, status FROM cohort_membership_sweeps WHERE run_id = ANY($1)',
                    [[blockedRunId, unpromotedRunId, expiredRunId, flooredRunId]]
                )
            ).map((row) => [row.run_id, row.status])
        )
        expect(statuses).toEqual({
            [blockedRunId]: 'ready',
            [unpromotedRunId]: 'collecting',
            [expiredRunId]: 'abandoned',
            [flooredRunId]: 'sweeping',
        })
    })
})
