import { Message } from 'node-rdkafka'

import { AppMetricsOutput, DlqOutput, IngestionWarningsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { QuotaLimiting } from '~/common/services/quota-limiting.service'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'
import { TeamManager } from '~/common/utils/team-manager'
import { BatchingContext, BatchingPipeline } from '~/ingestion/framework/batching-pipeline'
import { newBatchingPipeline, perElement } from '~/ingestion/framework/builders'
import { aggregateKafkaDebugContexts, createBatch } from '~/ingestion/framework/helpers'
import { PipelineConfig } from '~/ingestion/framework/result-handling-pipeline'
import type { UnknownTokenRecorder } from '~/logs/services/unknown-token-recorder'
import { ValueMatcher } from '~/types'

import { createAggregateMetricsStep } from './aggregate-metrics-step'
import { createEmitFlaggedLabelsStep } from './emit-flagged-labels-step'
import { MetricsUsageAccumulator, MetricsUsageBatchContext } from './metrics-usage'
import { createKeepMetricsUsageStep, createMetricsUsageBeforeBatchStep } from './metrics-usage-steps'
import { MetricsOutput } from './outputs/outputs'
import { createPrepareMetricsMessageStep } from './prepare-metrics-message-step'
import { createProduceMetricsStep } from './produce-metrics-step'
import { createRateLimitMetricsStep } from './rate-limit-metrics-step'
import { MetricsRateLimiterService } from './services/metrics-rate-limiter.service'
import { MetricsMessageContext, MetricsPipelineInput } from './types'

export type MetricsIngestionOutputs = IngestionOutputs<
    MetricsOutput | DlqOutput | AppMetricsOutput | IngestionWarningsOutput
>

export interface MetricsIngestionPipelineConfig {
    outputs: MetricsIngestionOutputs
    promiseScheduler: PromiseScheduler
    teamManager: Pick<TeamManager, 'getTeam' | 'getTeamByToken'>
    quotaLimiting: Pick<QuotaLimiting, 'isTeamTokenQuotaLimited'>
    rateLimiter: Pick<MetricsRateLimiterService, 'filterMessages'>
    isAggregationEnabled: ValueMatcher<number>
    isLabelWarningEnabled: ValueMatcher<number>
    unknownTokens?: Pick<UnknownTokenRecorder, 'record'>
}

export type MetricsIngestionPipeline = BatchingPipeline<
    MetricsPipelineInput,
    void,
    MetricsMessageContext,
    MetricsUsageBatchContext,
    MetricsMessageContext & BatchingContext,
    never
>

export function createMetricsIngestionPipeline(config: MetricsIngestionPipelineConfig): MetricsIngestionPipeline {
    const {
        outputs,
        promiseScheduler,
        teamManager,
        quotaLimiting,
        rateLimiter,
        isAggregationEnabled,
        isLabelWarningEnabled,
        unknownTokens,
    } = config

    const pipelineConfig: PipelineConfig = { outputs, promiseScheduler, rejectOnDlqFailure: true }
    const sideEffects = { await: false }

    return newBatchingPipeline<
        MetricsPipelineInput,
        void,
        MetricsMessageContext,
        MetricsUsageBatchContext,
        MetricsMessageContext,
        never
    >(
        (before) => before.pipe(createMetricsUsageBeforeBatchStep()),
        (batch) =>
            batch
                .messageAware((b) =>
                    b
                        .pipeChunk(
                            perElement(createPrepareMetricsMessageStep(teamManager, quotaLimiting, unknownTokens))
                        )
                        .pipeChunk(perElement(createEmitFlaggedLabelsStep(outputs, isLabelWarningEnabled)))
                        .pipeChunk(createRateLimitMetricsStep(rateLimiter))
                        .pipeChunk(createAggregateMetricsStep(isAggregationEnabled))
                        .pipeChunk(perElement(createProduceMetricsStep(outputs)))
                )
                .handleResults(pipelineConfig)
                .handleSideEffects(promiseScheduler, sideEffects),
        (after) => after.pipe(createKeepMetricsUsageStep()),
        { concurrentBatches: 1 },
        { aggregateDebugContexts: aggregateKafkaDebugContexts }
    )
}

export async function runMetricsIngestionPipeline(
    pipeline: MetricsIngestionPipeline,
    messages: Message[]
): Promise<MetricsUsageAccumulator> {
    if (messages.length === 0) {
        return new MetricsUsageAccumulator()
    }

    const batch = createBatch(messages.map((message) => ({ message })))
    const feedResult = await pipeline.feed(batch, {})
    if (!feedResult.ok) {
        throw new Error(`metrics ingestion pipeline rejected feed: ${feedResult.kind} (${feedResult.reason})`)
    }

    let usage = new MetricsUsageAccumulator()
    let batchResult
    while ((batchResult = await pipeline.next()) !== null) {
        usage = batchResult.batchContext.usage
    }
    return usage
}
