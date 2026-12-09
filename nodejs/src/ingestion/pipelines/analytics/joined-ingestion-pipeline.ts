import { Message } from 'node-rdkafka'

import { GroupTypeManager } from '~/common/groups/group-type-manager'
import { HogTransformer } from '~/common/hog-transformations/hog-transformer.interface'
import {
    AppMetricsOutput,
    DlqOutput,
    GroupsOutput,
    HeatmapsIngestionOutput,
    IngestionWarningsOutput,
    OverflowOutput,
} from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { UsageRecordBatch } from '~/common/usage-ingestion/usage-record-batch'
import { EventIngestionRestrictionManager } from '~/common/utils/event-ingestion-restrictions'
import { EventSchemaEnforcementManager } from '~/common/utils/event-schema-enforcement-manager'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'
import { TeamManager } from '~/common/utils/team-manager'
import { newCommonIngestionPipeline } from '~/ingestion/common/common-ingestion-pipeline'
import { CookielessManager } from '~/ingestion/common/cookieless/cookieless-manager'
import { EventFilterManager } from '~/ingestion/common/event-filters'
import { FeatureFlagCalledDedupService } from '~/ingestion/common/feature-flag-called-dedup/feature-flag-called-dedup-service'
import { FlagEvaluationsService } from '~/ingestion/common/flag-evaluations/flag-evaluations-service'
import { BatchWritingGroupStore } from '~/ingestion/common/groups/batch-writing-group-store'
import { OverflowRedirectService } from '~/ingestion/common/overflow-redirect/overflow-redirect-service'
import { createMergeFoldPlanningStep } from '~/ingestion/common/persons/person-merge-fold'
import { PersonsStore } from '~/ingestion/common/persons/persons-store'
import { createDenyEventsStep } from '~/ingestion/common/steps/deny-events'
import {
    createEventFiltersBatchAppMetricsBeforeBatchStep,
    createFlushEventFiltersBatchAppMetricsStep,
} from '~/ingestion/common/steps/event-filters-steps'
import {
    createApplyEventRestrictionsStep,
    createEnrichSurveyPersonPropertiesStep,
    createRateLimitToOverflowStep,
} from '~/ingestion/common/steps/event-preprocessing'
import { EventPipelineRunnerOptions } from '~/ingestion/common/steps/event-processing/event-pipeline-options'
import { createFlushBatchStoresStep } from '~/ingestion/common/steps/event-processing/flush-batch-stores-step'
import { createFlushHogTransformerStep } from '~/ingestion/common/steps/event-processing/flush-hog-transformer-step'
import { createGroupStoreBeforeBatchStep } from '~/ingestion/common/steps/group-store-batch-step'
import { createPersonsStoreBeforeBatchStep } from '~/ingestion/common/steps/persons-store-batch-step'
import { prefetchTeamsStep } from '~/ingestion/common/steps/prefetch-teams-step'
import {
    createEventUsageBeforeBatchStep,
    createFlushEventUsageStep,
} from '~/ingestion/common/steps/usage-records-steps'
import { IngestionOverflowMode } from '~/ingestion/config'
import { TopHogRegistry, createTopHogWrapper } from '~/ingestion/framework/extensions/tophog'
import { ok } from '~/ingestion/framework/results'

import { EventSubpipelineConfig, EventSubpipelineInput, createEventSubpipeline } from './event-subpipeline'
import { EventOutput, FlagEvaluationsOutput, RealtimeOnlyEventsOutput } from './outputs'
import {
    PostTeamPreprocessingSubpipelineConfig,
    createPostTeamPreprocessingSubpipeline,
} from './post-team-preprocessing-subpipeline'
import { createRedirectHeatmapDataStep } from './steps/redirect-heatmap-data-step'

export interface JoinedIngestionPipelineConfig {
    eventSchemaEnforcementEnabled: boolean
    overflowMode: IngestionOverflowMode
    preservePartitionLocality: boolean
    personsPrefetchEnabled: boolean
    groupsPrefetchEnabled: boolean
    teamsPrefetchEnabled: boolean
    eventSchemasPrefetchEnabled: boolean
    hogFunctionsPrefetchEnabled: boolean
    heatmapRedirectEnabled: boolean
    outputs: IngestionOutputs<
        | EventOutput
        | FlagEvaluationsOutput
        | RealtimeOnlyEventsOutput
        | IngestionWarningsOutput
        | DlqOutput
        | OverflowOutput
        | GroupsOutput
        | AppMetricsOutput
        | HeatmapsIngestionOutput
    >
    perDistinctIdOptions: EventPipelineRunnerOptions
    /**
     * Maximum number of batches the BatchingPipeline will accept concurrently.
     * Sourced from `INGESTION_WORKER_CONCURRENT_BATCHES` and MUST match the
     * Rust consumer's per-worker stream cap — divergence causes either idle
     * capacity (consumer under-limits) or stalled stream reads at capacity.
     */
    concurrentBatches: number
    createEventUsageBatch: () => UsageRecordBatch
}

export interface JoinedIngestionPipelineDeps {
    personsStore: PersonsStore
    groupStore: BatchWritingGroupStore
    hogTransformer: HogTransformer
    eventFilterManager: EventFilterManager
    eventIngestionRestrictionManager: EventIngestionRestrictionManager
    eventSchemaEnforcementManager: EventSchemaEnforcementManager
    promiseScheduler: PromiseScheduler
    overflowRedirectService?: OverflowRedirectService
    overflowLaneTTLRefreshService?: OverflowRedirectService
    featureFlagCalledDedupService?: FeatureFlagCalledDedupService
    flagEvaluationsService?: FlagEvaluationsService
    teamManager: TeamManager
    cookielessManager: CookielessManager
    groupTypeManager: GroupTypeManager
    topHog: TopHogRegistry
}

export interface JoinedIngestionPipelineInput {
    message: Message
}

export interface JoinedIngestionPipelineContext {
    message: Message
}

function getTokenAndDistinctId(input: EventSubpipelineInput): string {
    const token = input.headers.token ?? ''
    const distinctId = input.event.distinct_id ?? ''
    return `${token}:${distinctId}`
}

export function createJoinedIngestionPipeline<
    TInput extends JoinedIngestionPipelineInput,
    TContext extends JoinedIngestionPipelineContext,
    CFeed extends object = Record<never, never>,
>(config: JoinedIngestionPipelineConfig, deps: JoinedIngestionPipelineDeps) {
    const {
        eventSchemaEnforcementEnabled,
        overflowMode,
        preservePartitionLocality,
        personsPrefetchEnabled,
        groupsPrefetchEnabled,
        teamsPrefetchEnabled,
        eventSchemasPrefetchEnabled,
        hogFunctionsPrefetchEnabled,
        heatmapRedirectEnabled,
        outputs,
        perDistinctIdOptions,
        concurrentBatches,
        createEventUsageBatch,
    } = config

    const {
        personsStore,
        groupStore,
        hogTransformer,
        eventFilterManager,
        eventIngestionRestrictionManager,
        eventSchemaEnforcementManager,
        promiseScheduler,
        overflowRedirectService,
        overflowLaneTTLRefreshService,
        featureFlagCalledDedupService,
        flagEvaluationsService,
        teamManager,
        cookielessManager,
        groupTypeManager,
        topHog,
    } = deps

    const topHogWrapper = createTopHogWrapper(topHog)

    const postTeamConfig: PostTeamPreprocessingSubpipelineConfig = {
        eventFilterManager,
        eventIngestionRestrictionManager,
        eventSchemaEnforcementManager,
        eventSchemaEnforcementEnabled,
        cookielessManager,
        overflowLaneTTLRefreshService,
        featureFlagCalledDedupService,
        personsPrefetchEnabled,
        groupsPrefetchEnabled,
        eventSchemasPrefetchEnabled,
        hogFunctionsPrefetchEnabled,
        groupTypeManager,
        hogTransformer,
    }

    const perEventConfig: EventSubpipelineConfig = {
        options: perDistinctIdOptions,
        outputs,
        teamManager,
        groupTypeManager,
        hogTransformer,
        topHog: topHogWrapper,
        flagEvaluationsService,
    }

    const mergeFoldPlanningStep = createMergeFoldPlanningStep<EventSubpipelineInput>(perDistinctIdOptions)

    return (
        newCommonIngestionPipeline<TInput, TContext, OverflowOutput>({
            teamManager,
            outputs,
            promiseScheduler,
            topHog,
            // Batch stores are singleton persistent caches, but each batch receives a
            // batch-bound view so entries can be reference-counted and released after
            // that batch's flush lifecycle completes. The Rust consumer's per-worker
            // stream caps un-acked batches at the same value
            // (INGESTION_WORKER_CONCURRENT_BATCHES).
            concurrentBatches,
        })
            .beforeBatch((beforeBatch) =>
                beforeBatch
                    .pipe(createEventFiltersBatchAppMetricsBeforeBatchStep(outputs))
                    .pipe(createEventUsageBeforeBatchStep(createEventUsageBatch))
                    .pipe(createPersonsStoreBeforeBatchStep(personsStore))
                    .pipe(createGroupStoreBeforeBatchStep(groupStore))
            )
            // Header-only steps: token-level deny list and restrictions. Cheap; runs
            // per-event before we touch the body.
            .parseHeaders()
            .pipe(createDenyEventsStep(['$exception', '$$client_ingestion_warning', '$$heatmap']))
            .pipe(
                createApplyEventRestrictionsStep(eventIngestionRestrictionManager, {
                    overflowMode,
                    preservePartitionLocality,
                    pipelineWritesPersons: true,
                })
            )
            // Rate-limit events to overflow before parsing the body, keyed on the
            // Kafka message key — the partition key capture computed. Cookieless
            // events count under token:client_ip, so one IP's cookieless stream
            // is budgeted as a single partition key.
            .pipeChunk(createRateLimitToOverflowStep(preservePartitionLocality, overflowRedirectService))
            // Warm the team cache for the chunk's tokens in one batched load while message
            // bodies parse, so the per-event lookups in resolveTeam hit cache or coalesce
            // onto the in-flight load instead of paying a serial load per token.
            .pipeChunk(prefetchTeamsStep(teamManager, teamsPrefetchEnabled))
            .parseMessage()
            // Splits heatmap data where capture splits it for legacy events: before any step that can
            // drop the event or rewrite its distinct id, so the heatmaps pipeline sees the same input.
            .pipe(
                heatmapRedirectEnabled ? createRedirectHeatmapDataStep(outputs) : (input) => Promise.resolve(ok(input))
            )
            .resolveTeam()
            .pipe(createEnrichSurveyPersonPropertiesStep())
            .compose((b) => createPostTeamPreprocessingSubpipeline(b, postTeamConfig))
            // Group by token:distinctId and process each group concurrently.
            // Events within each group are processed sequentially, after the
            // merge-fold planning step has scanned the group's chunk. Whether
            // the step plans anything is its own config-driven decision; when
            // folding is disabled it passes every event through unplanned.
            .concurrentlyPerGroup(getTokenAndDistinctId, (group) =>
                group
                    .pipeChunk(mergeFoldPlanningStep)
                    .sequentially((event) => createEventSubpipeline(event, perEventConfig))
            )
            .afterBatch((afterBatch) =>
                afterBatch
                    .pipe(createFlushBatchStoresStep({ personsStore, groupStore, outputs }))
                    .pipe(createFlushEventFiltersBatchAppMetricsStep())
                    .pipe(createFlushEventUsageStep())
                    .pipe(createFlushHogTransformerStep(hogTransformer))
            )
            .build<CFeed>()
    )
}
