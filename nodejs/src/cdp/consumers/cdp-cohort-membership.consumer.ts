import { Message } from 'node-rdkafka'
import { Counter } from 'prom-client'
import { z } from 'zod'

import { KAFKA_COHORT_MEMBERSHIP_CHANGED, KAFKA_COHORT_RECONCILE_MARKERS } from '~/common/config/kafka-topics'
import { getKafkaConfigFromEnv } from '~/common/kafka/config'
import { KafkaConsumerInterface, START_AT_LATEST, createKafkaConsumer } from '~/common/kafka/consumer'
import { DEFAULT_PRODUCER_BROKER_LIST } from '~/common/outputs/kafka-producer-config'
import { instrumentFn } from '~/common/tracing/tracing-utils'
import { PostgresUse, TransactionClient } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { HealthCheckResult } from '../../types'
import type { CdpConfig } from '../config'
import { KafkaWarpstreamIngestionProducerEnvConfig, WARPSTREAM_INGESTION_PRODUCER } from '../outputs/producers'
import {
    CohortMembershipSweeper,
    MembershipWatermarks,
    PRODUCER_VERSION_FORMAT,
    VERSIONLESS,
} from '../services/cohort-membership/sweeper.service'
import { CdpConsumerBase, CdpConsumerBaseConfig, CdpConsumerBaseDeps } from './cdp-base.consumer'

export type CdpCohortMembershipConsumerConfig = CdpConsumerBaseConfig &
    Pick<
        CdpConfig,
        | 'COHORT_MEMBERSHIP_VERSION_WRITES_ENABLED'
        | 'COHORT_MEMBERSHIP_SWEEP_ENABLED'
        | 'COHORT_MEMBERSHIP_SWEEP_INTERVAL_MS'
        | 'COHORT_MEMBERSHIP_SWEEP_BATCH_SIZE'
        | 'COHORT_MEMBERSHIP_SWEEP_CLAIM_TIMEOUT_MS'
        | 'COHORT_MEMBERSHIP_SWEEP_ABANDON_AFTER_DAYS'
    > &
    Pick<KafkaWarpstreamIngestionProducerEnvConfig, 'KAFKA_WARPSTREAM_INGESTION_PRODUCER_METADATA_BROKER_LIST'>

function membershipClusterId(): string {
    return String(getKafkaConfigFromEnv('CONSUMER')['metadata.broker.list'] ?? 'kafka:9092')
}

const versionlessChanges = new Counter({
    name: 'cdp_cohort_membership_versionless_changes',
    help: 'Membership changes accepted as versionless because their version stamp was missing or broke the producer contract',
})

export const CohortMembershipChangeSchema = z.object({
    person_id: z.guid(),
    cohort_id: z.number(),
    team_id: z.number(),
    status: z.enum(['entered', 'left']),
    last_updated: z.string().optional(),
    origin: z.string().optional(),
    run_id: z.guid().optional(),
})

export type CohortMembershipChange = z.infer<typeof CohortMembershipChangeSchema>

export function isCohortMembershipControlRecord(message: unknown): boolean {
    return typeof message === 'object' && message !== null && typeof (message as { type?: unknown }).type === 'string'
}

type PartitionProgress = {
    partition: number
    nextOffset: number
}

type SnapshotMark = {
    runId: string
    cohortId: number
    teamId: number
    minVersion: string
    rows: number
}

function partitionProgressFromMessages(messages: Message[]): PartitionProgress[] {
    const maxOffsets = new Map<number, number>()

    for (const message of messages) {
        const current = maxOffsets.get(message.partition)
        if (current === undefined || message.offset > current) {
            maxOffsets.set(message.partition, message.offset)
        }
    }

    return Array.from(maxOffsets, ([partition, offset]) => ({ partition, nextOffset: offset + 1 }))
}

function collectSnapshotMarks(changes: CohortMembershipChange[]): SnapshotMark[] {
    const marks = new Map<string, SnapshotMark>()

    for (const change of changes) {
        if (change.origin !== 'reconcile' || !change.run_id) {
            continue
        }

        if (!change.last_updated) {
            logger.warn('Reconcile membership change without a version, collapsing the run threshold', {
                run_id: change.run_id,
                cohort_id: change.cohort_id,
                team_id: change.team_id,
            })
        }
        const version = change.last_updated ?? VERSIONLESS

        const key = `${change.run_id}:${change.cohort_id}`
        const existing = marks.get(key)

        if (!existing) {
            marks.set(key, {
                runId: change.run_id,
                cohortId: change.cohort_id,
                teamId: change.team_id,
                minVersion: version,
                rows: 1,
            })
            continue
        }

        existing.rows += 1
        if (version < existing.minVersion) {
            existing.minVersion = version
        }
    }

    return Array.from(marks.values()).sort((a, b) => a.runId.localeCompare(b.runId) || a.cohortId - b.cohortId)
}

export class CdpCohortMembershipConsumer extends CdpConsumerBase<CdpCohortMembershipConsumerConfig> {
    protected name = 'CdpCohortMembershipConsumer'
    private kafkaConsumer: KafkaConsumerInterface
    private markerKafkaConsumer: KafkaConsumerInterface | null = null
    private sweeper: CohortMembershipSweeper | null = null
    private membershipCluster = membershipClusterId()

    constructor(config: CdpCohortMembershipConsumerConfig, deps: CdpConsumerBaseDeps) {
        super(config, deps)
        this.kafkaConsumer = createKafkaConsumer({
            groupId: 'cdp-cohort-membership-consumer',
            topic: KAFKA_COHORT_MEMBERSHIP_CHANGED,
        })

        if (config.COHORT_MEMBERSHIP_SWEEP_ENABLED && !config.COHORT_MEMBERSHIP_VERSION_WRITES_ENABLED) {
            throw new Error(
                'COHORT_MEMBERSHIP_SWEEP_ENABLED requires COHORT_MEMBERSHIP_VERSION_WRITES_ENABLED: ' +
                    'version writes turn on first and off last, sweeping turns on last and off first'
            )
        }

        if (config.COHORT_MEMBERSHIP_SWEEP_ENABLED) {
            const floorCluster =
                config.KAFKA_WARPSTREAM_INGESTION_PRODUCER_METADATA_BROKER_LIST || DEFAULT_PRODUCER_BROKER_LIST
            if (floorCluster !== this.membershipCluster) {
                throw new Error(
                    'COHORT_MEMBERSHIP_SWEEP_ENABLED requires KAFKA_WARPSTREAM_INGESTION_PRODUCER_METADATA_BROKER_LIST ' +
                        `to name the brokers this consumer reads (${this.membershipCluster}), not ${floorCluster}`
                )
            }

            this.markerKafkaConsumer = createKafkaConsumer(
                { groupId: 'cdp-cohort-membership-sweeper', topic: KAFKA_COHORT_RECONCILE_MARKERS },
                START_AT_LATEST
            )
            this.sweeper = new CohortMembershipSweeper(config, deps.postgres, {
                cluster: this.membershipCluster,
                topic: KAFKA_COHORT_MEMBERSHIP_CHANGED,
                captureMembershipWatermarks: () => this.captureMembershipWatermarks(),
                refreshConsumerProgress: () => this.refreshConsumerProgressFromCommittedOffsets(),
                producer: deps.cdpProducerRegistry.getProducer(WARPSTREAM_INGESTION_PRODUCER),
            })
        }
    }

    private async refreshConsumerProgressFromCommittedOffsets(): Promise<void> {
        const committed = await this.kafkaConsumer.committedOffsets()

        const progress = committed
            .filter((entry) => entry.topic === KAFKA_COHORT_MEMBERSHIP_CHANGED && entry.offset >= 0)
            .map((entry) => ({ partition: entry.partition, nextOffset: entry.offset }))

        if (progress.length === 0) {
            return
        }

        await this.upsertConsumerProgress(PostgresUse.BEHAVIORAL_COHORTS_RW, progress)
    }

    private async captureMembershipWatermarks(): Promise<MembershipWatermarks> {
        const metadata = await this.kafkaConsumer.getPartitionsForTopic(KAFKA_COHORT_MEMBERSHIP_CHANGED)

        if (metadata.length === 0) {
            throw new Error(`No partition metadata for ${KAFKA_COHORT_MEMBERSHIP_CHANGED}`)
        }

        const known = await this.deps.postgres.query<{ count: string }>(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            'SELECT COUNT(*) AS count FROM cohort_membership_consumer_progress WHERE cluster = $1 AND topic = $2',
            [this.membershipCluster, KAFKA_COHORT_MEMBERSHIP_CHANGED],
            'countCohortMembershipProgressPartitions'
        )

        const knownPartitions = Number(known.rows[0]?.count ?? 0)
        if (knownPartitions === 0) {
            throw new Error(
                `No recorded consumer progress for ${KAFKA_COHORT_MEMBERSHIP_CHANGED} on this cluster yet, ` +
                    'cannot validate partition metadata'
            )
        }
        if (metadata.length < knownPartitions) {
            throw new Error(
                `Partial partition metadata for ${KAFKA_COHORT_MEMBERSHIP_CHANGED}: ` +
                    `broker reported ${metadata.length}, consumer progress covers ${knownPartitions}`
            )
        }

        const results = await Promise.all(
            metadata.map(async ({ id: partition }) => {
                const [, high] = await this.kafkaConsumer.queryWatermarkOffsets(
                    KAFKA_COHORT_MEMBERSHIP_CHANGED,
                    partition
                )
                return { partition, high }
            })
        )

        const watermarks: MembershipWatermarks = {}
        for (const { partition, high } of results) {
            watermarks[partition] = high
        }

        return watermarks
    }

    private async persistCohortMembershipChanges(
        changes: CohortMembershipChange[],
        progress: PartitionProgress[] = []
    ): Promise<void> {
        if (changes.length === 0 && progress.length === 0) {
            return
        }

        try {
            const versionAware = this.config.COHORT_MEMBERSHIP_VERSION_WRITES_ENABLED
            const deduped = new Map<string, CohortMembershipChange>()
            for (const change of changes) {
                const key = `${change.team_id}:${change.cohort_id}:${change.person_id}`
                const existing = deduped.get(key)
                if (
                    !existing ||
                    !versionAware ||
                    !change.last_updated ||
                    change.last_updated >= (existing.last_updated ?? '')
                ) {
                    deduped.set(key, change)
                }
            }

            if (!this.config.COHORT_MEMBERSHIP_VERSION_WRITES_ENABLED) {
                if (deduped.size > 0) {
                    await this.upsertMembershipRowsWithoutVersion(Array.from(deduped.values()))
                }
                return
            }

            const marks = collectSnapshotMarks(changes)

            await this.deps.postgres.transaction(
                PostgresUse.BEHAVIORAL_COHORTS_RW,
                'cohortMembershipBatch',
                async (tx) => {
                    if (deduped.size > 0) {
                        await this.upsertMembershipRows(tx, Array.from(deduped.values()))
                    }
                    if (marks.length > 0) {
                        await this.upsertSnapshotMarks(tx, marks)
                    }
                    if (progress.length > 0) {
                        await this.upsertConsumerProgress(tx, progress)
                    }
                }
            )
        } catch (error) {
            logger.error('Failed to process batch cohort membership changes', {
                error,
                count: changes.length,
            })
            throw error
        }
    }

    private async upsertMembershipRows(tx: TransactionClient, changes: CohortMembershipChange[]): Promise<void> {
        await this.deps.postgres.query(
            tx,
            `
                INSERT INTO cohort_membership (team_id, cohort_id, person_id, in_cohort, last_updated, version)
                SELECT unnest($1::bigint[]), unnest($2::bigint[]), unnest($3::uuid[]),
                       unnest($4::boolean[]), CURRENT_TIMESTAMP, unnest($5::timestamp[])
                ON CONFLICT (team_id, cohort_id, person_id)
                DO UPDATE SET
                    in_cohort = EXCLUDED.in_cohort,
                    last_updated = CURRENT_TIMESTAMP,
                    version = GREATEST(cohort_membership.version, EXCLUDED.version)
                WHERE EXCLUDED.version = '${VERSIONLESS}'
                   OR EXCLUDED.version >= cohort_membership.version
            `,
            [
                changes.map((change) => change.team_id),
                changes.map((change) => change.cohort_id),
                changes.map((change) => change.person_id),
                changes.map((change) => change.status === 'entered'),
                changes.map((change) => change.last_updated ?? VERSIONLESS),
            ],
            'batchUpsertCohortMembership'
        )
    }

    private async upsertMembershipRowsWithoutVersion(changes: CohortMembershipChange[]): Promise<void> {
        await this.deps.postgres.query(
            PostgresUse.BEHAVIORAL_COHORTS_RW,
            `
                INSERT INTO cohort_membership (team_id, cohort_id, person_id, in_cohort, last_updated)
                SELECT unnest($1::bigint[]), unnest($2::bigint[]), unnest($3::uuid[]),
                       unnest($4::boolean[]), CURRENT_TIMESTAMP
                ON CONFLICT (team_id, cohort_id, person_id)
                DO UPDATE SET
                    in_cohort = EXCLUDED.in_cohort,
                    last_updated = CURRENT_TIMESTAMP
            `,
            [
                changes.map((change) => change.team_id),
                changes.map((change) => change.cohort_id),
                changes.map((change) => change.person_id),
                changes.map((change) => change.status === 'entered'),
            ],
            'batchUpsertCohortMembershipWithoutVersion'
        )
    }

    private async upsertSnapshotMarks(tx: TransactionClient, marks: SnapshotMark[]): Promise<void> {
        await this.deps.postgres.query(
            tx,
            `
                INSERT INTO cohort_membership_sweeps
                    (run_id, cohort_id, team_id, min_snapshot_version, snapshot_rows)
                SELECT unnest($1::uuid[]), unnest($2::bigint[]), unnest($3::bigint[]),
                       unnest($4::timestamp[]), unnest($5::bigint[])
                ON CONFLICT (run_id, cohort_id)
                DO UPDATE SET
                    min_snapshot_version = LEAST(
                        cohort_membership_sweeps.min_snapshot_version,
                        EXCLUDED.min_snapshot_version
                    ),
                    snapshot_rows = cohort_membership_sweeps.snapshot_rows + EXCLUDED.snapshot_rows,
                    updated_at = CURRENT_TIMESTAMP
            `,
            [
                marks.map((mark) => mark.runId),
                marks.map((mark) => mark.cohortId),
                marks.map((mark) => mark.teamId),
                marks.map((mark) => mark.minVersion),
                marks.map((mark) => mark.rows),
            ],
            'markCohortMembershipSnapshot'
        )
    }

    private async upsertConsumerProgress(
        target: PostgresUse | TransactionClient,
        progress: PartitionProgress[]
    ): Promise<void> {
        const sorted = [...progress].sort((a, b) => a.partition - b.partition)

        await this.deps.postgres.query(
            target,
            `
                INSERT INTO cohort_membership_consumer_progress (cluster, topic, partition, next_offset)
                SELECT $1, $2, unnest($3::int[]), unnest($4::bigint[])
                ON CONFLICT (cluster, topic, partition)
                DO UPDATE SET
                    next_offset = GREATEST(
                        cohort_membership_consumer_progress.next_offset,
                        EXCLUDED.next_offset
                    ),
                    updated_at = CURRENT_TIMESTAMP
            `,
            [
                this.membershipCluster,
                KAFKA_COHORT_MEMBERSHIP_CHANGED,
                sorted.map((entry) => entry.partition),
                sorted.map((entry) => entry.nextOffset),
            ],
            'upsertCohortMembershipProgress'
        )
    }

    private _parseAndValidateBatch(messages: Message[]): CohortMembershipChange[] {
        const cohortMembershipChanges: CohortMembershipChange[] = []

        for (const message of messages) {
            try {
                const messageValue = message.value?.toString()
                if (!messageValue) {
                    throw new Error('Empty message received')
                }

                const parsedMessage = parseJSON(messageValue)
                if (isCohortMembershipControlRecord(parsedMessage)) {
                    continue
                }

                const validationResult = CohortMembershipChangeSchema.safeParse(parsedMessage)

                if (!validationResult.success) {
                    logger.error('Invalid cohort membership change message', {
                        errors: validationResult.error.issues,
                        message: messageValue,
                    })
                    throw new Error(`Invalid cohort membership change message: ${validationResult.error.message}`)
                }

                const cohortMembershipChange = validationResult.data

                if (
                    cohortMembershipChange.last_updated &&
                    !PRODUCER_VERSION_FORMAT.test(cohortMembershipChange.last_updated)
                ) {
                    logger.warn('Dropping an off-format membership version', {
                        last_updated: cohortMembershipChange.last_updated,
                        team_id: cohortMembershipChange.team_id,
                        cohort_id: cohortMembershipChange.cohort_id,
                    })
                    cohortMembershipChange.last_updated = undefined
                }
                if (cohortMembershipChange.last_updated === undefined) {
                    versionlessChanges.inc()
                }

                cohortMembershipChanges.push(cohortMembershipChange)
            } catch (error) {
                logger.error('Error processing cohort membership change message', {
                    error,
                    message: message.value?.toString(),
                })
                throw error
            }
        }

        return cohortMembershipChanges
    }

    private async handleBatch(messages: Message[]): Promise<void> {
        const cohortMembershipChanges = this._parseAndValidateBatch(messages)
        const progress = this.config.COHORT_MEMBERSHIP_VERSION_WRITES_ENABLED
            ? partitionProgressFromMessages(messages)
            : []
        await this.persistCohortMembershipChanges(cohortMembershipChanges, progress)
    }

    public override async start(): Promise<void> {
        await super.start()

        logger.info('🚀', `${this.name} starting...`)

        await this.kafkaConsumer.connect(async (messages) => {
            logger.info('🔁', `${this.name} - handling batch`, {
                size: messages.length,
            })

            return instrumentFn('cdpCohortMembershipConsumer.handleEachBatch', async () => {
                await this.handleBatch(messages)
            })
        })

        if (this.markerKafkaConsumer && this.sweeper) {
            const markerPartitions = await this.kafkaConsumer.getPartitionsForTopic(KAFKA_COHORT_RECONCILE_MARKERS)
            if (markerPartitions.length === 0) {
                throw new Error(
                    `COHORT_MEMBERSHIP_SWEEP_ENABLED is set but ${KAFKA_COHORT_RECONCILE_MARKERS} has no partitions`
                )
            }

            await this.markerKafkaConsumer.connect(async (messages) => {
                return instrumentFn('cdpCohortMembershipConsumer.handleMarkerBatch', async () => {
                    await this.handleMarkerBatch(messages)
                })
            })

            this.sweeper.start()
        }
    }

    private async handleMarkerBatch(messages: Message[]): Promise<void> {
        const sweeper = this.sweeper
        if (!sweeper) {
            return
        }

        try {
            await sweeper.applyMarkers(sweeper.parseMarkers(messages))
        } catch (error) {
            logger.error('Failed to process a reconcile marker batch', {
                error: String(error),
                count: messages.length,
            })
        }
    }

    public override async stop(): Promise<void> {
        logger.info('💤', `Stopping ${this.name}...`)
        await this.sweeper?.stop()
        await this.markerKafkaConsumer?.disconnect()
        await this.kafkaConsumer.disconnect()

        await super.stop()
        logger.info('💤', `${this.name} stopped!`)
    }

    public isHealthy(): HealthCheckResult {
        const results = [this.kafkaConsumer.isHealthy(), this.markerKafkaConsumer?.isHealthy()].filter(
            (result): result is HealthCheckResult => result !== undefined
        )

        return results.find((result) => result.status !== 'ok') ?? results[0]
    }
}
