import { GroupsOutput, IngestionWarningsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { MessageSizeTooLarge } from '~/common/utils/db/error'
import { logger } from '~/common/utils/logger'
import { BatchWritingGroupStore } from '~/ingestion/common/groups/batch-writing-group-store'
import { GroupFlushResult } from '~/ingestion/common/groups/group-store.interface'
import { emitIngestionWarning } from '~/ingestion/common/ingestion-warnings'
import { PersonSession } from '~/ingestion/common/persons/person-session'
import { BatchWritingStore } from '~/ingestion/common/stores/batch-writing-store'
import {
    batchStoreFlushCacheEntriesHistogram,
    batchStoreFlushDirtyEntriesHistogram,
    batchStoreFlushKafkaMessagesHistogram,
    batchStoreFlushLatencyHistogram,
    batchStoreFlushOperationsCounter,
    batchStoreFlushReferencedBatchesHistogram,
    batchStoreFlushResultRecordsHistogram,
    batchStoreFlushTriggerBatchSizeHistogram,
} from '~/ingestion/common/stores/metrics'
import { AfterBatchStep } from '~/ingestion/framework/batching-pipeline'
import { ok } from '~/ingestion/framework/results'

export type FlushBatchStoresOutputs = IngestionOutputs<GroupsOutput | IngestionWarningsOutput>

export interface FlushBatchStoresStepConfig {
    personsStore: PersonSession
    groupStore: BatchWritingGroupStore
    outputs: FlushBatchStoresOutputs
}

type BatchStoreName = 'person' | 'group'

/**
 * AfterBatch hook that flushes person and group stores and returns the
 * Kafka produce promises for group updates as side effects. Person updates
 * reach Kafka through PersonHog.
 *
 * Called once per batch after all events have been processed.
 *
 * The step:
 * 1. Flushes both person and group stores (blocking)
 * 2. Creates Kafka produce promises for the group updates
 * 3. Returns those promises as side effects (non-blocking)
 *
 * This allows the pipeline to handle Kafka produces the same way it handles
 * event emission - as side effects that can be scheduled and awaited separately
 * from the consumer commit.
 *
 * @param config - Configuration containing the stores and Kafka producer
 * @param config.personsStore - The person store (singleton per consumer)
 * @param config.groupStore - The group store (singleton per consumer)
 * @param config.outputs - Output producer for sending group updates
 *
 * @returns An afterBatch step that flushes both stores
 */
export function createFlushBatchStoresStep<TOutput, COutput, CBatch, R extends string = never>(
    config: FlushBatchStoresStepConfig
): AfterBatchStep<TOutput, COutput, CBatch, R> {
    const { personsStore, groupStore, outputs } = config

    return async function flushBatchStoresStep(input) {
        batchStoreFlushTriggerBatchSizeHistogram.observe(input.elements.length)

        try {
            // Flush both stores in parallel (still blocking).
            // Their caches persist across batches by design under concurrentBatches > 1.
            const [groupResults] = await Promise.all([
                flushStore('group', groupStore),
                flushStore('person', personsStore),
            ])
            batchStoreFlushResultRecordsHistogram.observe({ store: 'group' }, groupResults.length)
            batchStoreFlushKafkaMessagesHistogram.observe(
                { store: 'group' },
                groupResults.reduce((count, record) => count + record.messages.length, 0)
            )

            logger.info('🔄', 'flushBatchStoresStep: Flushed stores', {
                batchSize: input.elements.length,
                groupStoreMessageCount: groupResults.length,
            })

            return ok(input, createGroupProducePromises(groupResults, outputs))
        } catch (error) {
            // A failed flush fails the whole batch.
            logger.error('❌', 'flushBatchStoresStep: Failed to flush stores', {
                error,
                batchSize: input.elements.length,
            })
            throw error
        } finally {
            // Always release the batch to prevent refcount leaks, even on flush failure.
            personsStore.releaseBatch(input.batchId)
            groupStore.releaseBatch(input.batchId)
        }
    }
}

async function flushStore<TFlushResult>(
    store: BatchStoreName,
    batchWritingStore: BatchWritingStore<TFlushResult>
): Promise<TFlushResult> {
    const flushStats = batchWritingStore.getFlushStats()
    batchStoreFlushDirtyEntriesHistogram.observe({ store }, flushStats.dirtyEntryCount)
    batchStoreFlushReferencedBatchesHistogram.observe({ store }, flushStats.referencedBatchCount)
    batchStoreFlushCacheEntriesHistogram.observe({ store }, flushStats.cacheEntryCount)

    const flushStartTime = performance.now()
    try {
        const flushResult = await batchWritingStore.flush()
        const latencySeconds = (performance.now() - flushStartTime) / 1000
        batchStoreFlushLatencyHistogram.observe({ store, outcome: 'success' }, latencySeconds)
        batchStoreFlushOperationsCounter.inc({ store, outcome: 'success' })
        return flushResult
    } catch (error) {
        const latencySeconds = (performance.now() - flushStartTime) / 1000
        batchStoreFlushLatencyHistogram.observe({ store, outcome: 'error' }, latencySeconds)
        batchStoreFlushOperationsCounter.inc({ store, outcome: 'error' })
        throw error
    }
}

/**
 * Creates Kafka produce promises for all group store flush results:
 * MessageSizeTooLarge emits an ingestion warning (non-fatal), other errors
 * fail the side effect.
 *
 * Exported so callers outside the batch pipeline (e.g. the ingestion API
 * server's shutdown cleanup) can produce a bare `groupStore.flush()` result
 * without duplicating the MessageSizeTooLarge handling.
 */
export function createGroupProducePromises(
    groupResults: GroupFlushResult[],
    outputs: FlushBatchStoresOutputs
): Promise<unknown>[] {
    const promises: Promise<unknown>[] = []

    for (const record of groupResults) {
        for (const message of record.messages) {
            const promise = outputs
                .produce(message.output, {
                    key: null,
                    value: message.value,
                    teamId: record.teamId,
                })
                .catch((error) => {
                    if (error instanceof MessageSizeTooLarge) {
                        logger.warn('🪣', 'flushBatchStoresStep: Group message size too large', {
                            output: message.output,
                            teamId: record.teamId,
                            groupTypeIndex: record.groupTypeIndex,
                            groupKey: record.groupKey,
                        })
                        return emitIngestionWarning(outputs, record.teamId, {
                            type: 'group_upsert_message_size_too_large',
                            details: {
                                groupTypeIndex: record.groupTypeIndex,
                                groupKey: record.groupKey,
                            },
                            pipelineStep: 'flush',
                        })
                    } else {
                        logger.error('❌', 'flushBatchStoresStep: Failed to produce group message', {
                            error,
                            output: message.output,
                            teamId: record.teamId,
                            groupTypeIndex: record.groupTypeIndex,
                            groupKey: record.groupKey,
                        })
                        throw error
                    }
                })

            promises.push(promise)
        }
    }

    return promises
}
