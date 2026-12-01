import { DateTime } from 'luxon'
import { Counter } from 'prom-client'

import { HogFlow } from '~/cdp/schema/hogflow'
import { InternalFetchService } from '~/common/services/internal-fetch'
import { instrumentFn } from '~/common/tracing/tracing-utils'
import { logger, serializeError } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'
import { UUIDT } from '~/common/utils/utils'

import { HealthCheckResult, HealthCheckResultError, HealthCheckResultOk, PluginsServerConfig, Team } from '../../types'
import type { CyclotronV2DequeuedJob, CyclotronV2JobInit, CyclotronV2Worker } from '../services/cyclotron-v2'
import {
    BatchResolverFailureReason,
    BatchResolverState,
    MAX_RESOLVER_ATTEMPTS,
    deserializeResolverState,
    serializeResolverState,
} from '../services/hogflows/batch-resolver.types'
import {
    AudienceFetchTimeoutError,
    HogFlowBatchPersonQueryService,
} from '../services/hogflows/hogflow-batch-person-query.service'
import { hasSensitiveMessageStep } from '../services/hogflows/hogflow-sensitivity'
import { RealtimeCohortAudienceService } from '../services/hogflows/realtime-cohort-audience.service'
import { invocationToV2JobInit } from '../services/job-queue/job-queue-postgres-v2'
import { CyclotronJobInvocationHogFlow } from '../types'
import {
    convertAccountBatchHogFlowRequestToHogFunctionInvocationGlobals,
    convertBatchHogFlowRequestToHogFunctionInvocationGlobals,
    logEntry,
} from '../utils'
import { convertToHogFunctionFilterGlobal } from '../utils/hog-function-filtering'
import { CdpConsumerBase, CdpConsumerBaseDeps } from './cdp-base.consumer'
import { counterBatchHogFlowTriggerFailed } from './metrics'

const audienceFailureReason = (error: unknown): string => {
    if (error instanceof AudienceFetchTimeoutError) {
        return (
            `Audience query timed out after ${Math.round(error.timeoutMs / 1000)}s on the last of ` +
            `${MAX_RESOLVER_ATTEMPTS} attempts. Use fewer or simpler audience filters, or a smaller audience.`
        )
    }
    return `Audience fetch failed permanently after ${MAX_RESOLVER_ATTEMPTS} attempts`
}

const RETRY_BACKOFF_MS = 5_000
const HEARTBEAT_INTERVAL_MS = 10_000
const AUDIENCE_SNAPSHOT_POLL_INTERVAL_MS = 15_000

const counterBatchHogFlowAudienceTruncated = new Counter({
    name: 'cdp_batch_hog_flow_audience_truncated',
    help: 'A batch hog flow run hit the per-team maxAudienceSize cap before finishing the audience',
    labelNames: ['hog_flow_id'],
})

const counterBatchHogFlowResolverPagesProcessed = new Counter({
    name: 'cdp_batch_hog_flow_resolver_pages_processed',
    help: 'Total pages processed by the cyclotron-based batch resolver',
    labelNames: ['outcome'],
})

const counterBatchHogFlowResolverCohortWait = new Counter({
    name: 'cdp_batch_hog_flow_resolver_cohort_wait',
    help: 'Batch resolvers parked on a realtime cohort that is still calculating, by what woke them',
    labelNames: ['outcome'],
})

const counterBatchHogFlowResolverSnapshotWait = new Counter({
    name: 'cdp_batch_hog_flow_resolver_snapshot_wait',
    help: 'Batch resolvers that asked Django about their audience snapshot, by what the answer was',
    labelNames: ['outcome'],
})

const counterBatchHogFlowResolverJobs = new Counter({
    name: 'cdp_batch_hog_flow_resolver_jobs',
    help: 'Batch hog flow resolver jobs by lifecycle outcome',
    labelNames: ['outcome', 'reason'],
})

export class CdpCyclotronWorkerBatchResolve extends CdpConsumerBase<PluginsServerConfig> {
    protected name = 'CdpCyclotronWorkerBatchResolve'

    constructor(
        config: PluginsServerConfig,
        deps: CdpConsumerBaseDeps,
        private cyclotronWorker: CyclotronV2Worker,
        private hogFlowBatchPersonQueryService: HogFlowBatchPersonQueryService,
        private internalFetchService: InternalFetchService
    ) {
        super(config, deps)
        this.realtimeCohortAudience = new RealtimeCohortAudienceService(deps.postgres)
    }

    private realtimeCohortAudience: RealtimeCohortAudienceService

    public override async start(): Promise<void> {
        await super.start()

        await this.cyclotronWorker.connect(async (jobs) => {
            for (const job of jobs) {
                await this.processResolverJob(job)
            }
        })

        logger.info('🔁', `${this.name} started`)
    }

    public override async stop(): Promise<void> {
        logger.info('💤', `${this.name} stopping...`)
        await this.cyclotronWorker.disconnect()
        await super.stop()
        logger.info('💤', `${this.name} stopped`)
    }

    public isHealthy(): HealthCheckResult {
        return this.cyclotronWorker.isHealthy()
            ? new HealthCheckResultOk()
            : new HealthCheckResultError('Cyclotron worker is not healthy', { name: this.name })
    }

    private async processResolverJob(job: CyclotronV2DequeuedJob): Promise<void> {
        if (job.cancelRequestedAt) {
            await this.cancelResolverJob(job)
            return
        }

        let state: BatchResolverState
        try {
            state = deserializeResolverState(job.state)
        } catch (err) {
            counterBatchHogFlowResolverPagesProcessed.labels({ outcome: 'invalid_state' }).inc()
            counterBatchHogFlowResolverJobs.labels({ outcome: 'failed', reason: 'invalid_state' }).inc()
            logger.error('🔴', `${this.name} - invalid resolver state, failing job`, {
                jobId: job.id,
                teamId: job.teamId,
                functionId: job.functionId,
                parentRunId: job.parentRunId,
                error: serializeError(err),
            })
            captureException(err, {
                tags: { resolver_error: 'invalid_state', jobId: job.id, parentRunId: job.parentRunId ?? '' },
            })
            await job.fail()
            return
        }

        if (
            !state.pendingTerminal &&
            state.cursor === null &&
            state.pagesProcessed === 0 &&
            state.attempts === 0 &&
            !state.audienceSnapshot?.requested
        ) {
            counterBatchHogFlowResolverJobs.labels({ outcome: 'started', reason: '' }).inc()
        }

        const heartbeat = setInterval(() => {
            job.heartbeat().catch((err) => {
                logger.warn('⚠️', `${this.name} - failed to heartbeat resolver job`, {
                    jobId: job.id,
                    error: String(err),
                })
            })
        }, HEARTBEAT_INTERVAL_MS)

        try {
            if (state.pendingTerminal) {
                try {
                    await this.processTerminalWrite(job, state)
                } catch (err) {
                    counterBatchHogFlowResolverPagesProcessed.labels({ outcome: 'terminal_write_failure' }).inc()
                    logger.error('🔴', `${this.name} - unexpected error in processTerminalWrite`, {
                        batchJobId: state.batchJobId,
                        pendingTerminal: state.pendingTerminal,
                        error: serializeError(err),
                    })
                    captureException(err, {
                        tags: { resolver_error: 'terminal_write_unhandled', batchJobId: state.batchJobId },
                    })
                    await job.reschedule({ scheduledAt: new Date(Date.now() + RETRY_BACKOFF_MS) })
                }
                return
            }

            const waitUntil = state.realtimeCohort?.waitUntil
            if (waitUntil) {
                await this.handleCohortWait(job, state, new Date(waitUntil))
                return
            }

            if (state.audienceSnapshot && !state.audienceSnapshot.ready) {
                await this.handleAudienceSnapshotWait(job, state)
                return
            }

            if (state.totalEnqueued >= state.maxAudienceSize) {
                await this.transitionToTruncatedTerminal(job, state)
                return
            }

            await this.processOnePage(job, state)
        } finally {
            clearInterval(heartbeat)
            await Promise.all([
                this.hogFunctionMonitoringService.flush(),
                this.invocationResultsService.invocationResultsRowsService.flush(),
            ]).catch((err) => {
                logger.warn('⚠️', `${this.name} - failed to flush monitoring after resolver dequeue`, {
                    error: serializeError(err),
                })
            })
        }
    }

    private async handleCohortWait(
        job: CyclotronV2DequeuedJob,
        state: BatchResolverState,
        waitUntil: Date
    ): Promise<void> {
        if (Date.now() < waitUntil.getTime()) {
            counterBatchHogFlowResolverCohortWait.labels({ outcome: 'early_wake' }).inc()
            await job.reschedule({ scheduledAt: waitUntil })
            return
        }
        counterBatchHogFlowResolverCohortWait.labels({ outcome: 'timed_out' }).inc()
        await this.transitionToFailedTerminal(
            job,
            state,
            'cohort_timeout',
            "the cohort didn't finish calculating in time, so nobody was sent this run. Start it again once the cohort is ready."
        )
    }

    private async handleAudienceSnapshotWait(job: CyclotronV2DequeuedJob, state: BatchResolverState): Promise<void> {
        const snapshot = state.audienceSnapshot!
        const team = await this.deps.teamManager.getTeam(state.teamId)
        if (!team) {
            await this.transitionToFailedTerminal(job, state, 'missing_entity', 'Workflow or team was deleted mid-run')
            return
        }

        let response: Awaited<ReturnType<HogFlowBatchPersonQueryService['requestAudienceSnapshot']>>
        try {
            response = await instrumentFn('cdpBatchResolve.requestAudienceSnapshot', () =>
                this.hogFlowBatchPersonQueryService.requestAudienceSnapshot(team, state.batchJobId, {
                    dedupeKey: state.dedupeKey,
                    maxAudienceSize: state.maxAudienceSize,
                })
            )
        } catch (err) {
            counterBatchHogFlowResolverSnapshotWait.labels({ outcome: 'request_failed' }).inc()
            const nextAttempts = state.attempts + 1
            if (nextAttempts >= MAX_RESOLVER_ATTEMPTS) {
                logger.error(
                    '🔴',
                    `${this.name} - audience snapshot request failed permanently after ${MAX_RESOLVER_ATTEMPTS} attempts`,
                    { batchJobId: state.batchJobId, error: serializeError(err) }
                )
                await this.transitionToFailedTerminal(job, state, 'fetch_failure', audienceFailureReason(err))
                return
            }
            logger.warn('⚠️', `${this.name} - audience snapshot request failed, will retry`, {
                batchJobId: state.batchJobId,
                attempts: nextAttempts,
                error: serializeError(err),
            })
            await job.reschedule({
                scheduledAt: new Date(Date.now() + RETRY_BACKOFF_MS),
                state: serializeResolverState({ ...state, attempts: nextAttempts }),
            })
            return
        }

        if (response.status === 'ready') {
            counterBatchHogFlowResolverSnapshotWait.labels({ outcome: 'ready' }).inc()
            logger.info('📝', `${this.name} - audience snapshot ready for batch ${state.batchJobId}`, {
                audienceSize: response.audience_size,
            })
            this.emitSkippedTestAccountFiltersLog(
                state,
                Array.isArray(response.skipped_test_account_filters) ? response.skipped_test_account_filters : []
            )
            await job.reschedule({
                scheduledAt: new Date(),
                state: serializeResolverState({
                    ...state,
                    audienceSnapshot: { ...snapshot, requested: true, ready: true },
                    attempts: 0,
                }),
            })
            return
        }

        if (response.status === 'failed') {
            counterBatchHogFlowResolverSnapshotWait.labels({ outcome: 'failed' }).inc()
            await this.transitionToFailedTerminal(
                job,
                state,
                'audience_query_failed',
                response.error || 'Audience query failed'
            )
            return
        }

        const waitUntil = new Date(snapshot.waitUntil)
        if (Date.now() >= waitUntil.getTime()) {
            counterBatchHogFlowResolverSnapshotWait.labels({ outcome: 'timed_out' }).inc()
            await this.transitionToFailedTerminal(
                job,
                state,
                'audience_snapshot_timeout',
                "the audience didn't finish resolving in time, so nobody was sent this run. Use fewer or simpler audience filters, or start it again later."
            )
            return
        }
        counterBatchHogFlowResolverSnapshotWait.labels({ outcome: 'resolving' }).inc()
        const nextPoll = Math.min(Date.now() + AUDIENCE_SNAPSHOT_POLL_INTERVAL_MS, waitUntil.getTime())
        await job.reschedule({
            scheduledAt: new Date(nextPoll),
            state: serializeResolverState({
                ...state,
                audienceSnapshot: { ...snapshot, requested: true },
                attempts: 0,
            }),
        })
    }

    private async cancelResolverJob(job: CyclotronV2DequeuedJob): Promise<void> {
        counterBatchHogFlowResolverJobs.labels({ outcome: 'canceled', reason: '' }).inc()
        this.hogFunctionMonitoringService.queueLogs(
            [
                {
                    team_id: job.teamId,
                    log_source: 'hog_flow',
                    log_source_id: job.parentRunId ?? job.functionId ?? '',
                    instance_id: job.parentRunId ?? job.id,
                    ...logEntry('info', 'Batch run canceled. The remaining audience will not receive this workflow.'),
                },
            ],
            'hog_flow'
        )
        await this.hogFunctionMonitoringService.flush().catch((err) => {
            logger.warn('⚠️', `${this.name} - failed to flush monitoring after resolver cancel`, {
                error: serializeError(err),
            })
        })
        await job.cancel()
        logger.info('🛑', `${this.name} - resolver job canceled`, {
            jobId: job.id,
            parentRunId: job.parentRunId,
        })
    }

    private async processOnePage(job: CyclotronV2DequeuedJob, state: BatchResolverState): Promise<void> {
        const [team, hogFlow] = await Promise.all([
            this.deps.teamManager.getTeam(state.teamId),
            this.hogFlowManager.getHogFlowCheckingPrimaryOnMiss(state.hogFlowId),
        ])

        if (!team || !hogFlow) {
            logger.error('🔴', `${this.name} - missing team or hogflow, failing resolver`, {
                teamId: state.teamId,
                hogFlowId: state.hogFlowId,
                batchJobId: state.batchJobId,
            })
            counterBatchHogFlowTriggerFailed.labels({ hog_flow_id: state.hogFlowId, reason: 'missing_entity' }).inc()
            await this.transitionToFailedTerminal(job, state, 'missing_entity', 'Workflow or team was deleted mid-run')
            return
        }

        if (state.pagesProcessed === 0 && (await this.isHogFlowQuotaLimited(hogFlow))) {
            await this.transitionToFailedTerminal(
                job,
                state,
                'quota_limited',
                'this project is over its workflows billing limit, so nobody was enrolled in this run. Raise the limit in billing, then start the run again.'
            )
            return
        }

        const isAccountAudience = state.filters.audience_type === 'accounts'

        let page: { ids: string[]; cursor: string | null; has_more: boolean; accountGroupType?: string }
        try {
            if (isAccountAudience) {
                const accountPage = await instrumentFn('cdpBatchResolve.getAccountAudiencePage', () =>
                    this.hogFlowBatchPersonQueryService.getAccountAudiencePage(team, state.filters, state.cursor)
                )
                page = {
                    ids: accountPage.accounts,
                    cursor: accountPage.cursor,
                    has_more: accountPage.has_more,
                    accountGroupType: accountPage.group_type,
                }
            } else {
                const realtimeCohort = state.realtimeCohort
                if (realtimeCohort && !this.config.BEHAVIORAL_COHORTS_DATABASE_URL) {
                    logger.error(
                        '🔴',
                        `${this.name} - realtime cohort audience without a behavioral cohorts database`,
                        {
                            batchJobId: state.batchJobId,
                            cohortId: realtimeCohort.id,
                        }
                    )
                    await this.transitionToFailedTerminal(
                        job,
                        state,
                        'realtime_cohort_unavailable',
                        "Sending to a real-time cohort isn't available here yet. Use a different audience."
                    )
                    return
                }
                if (realtimeCohort) {
                    page = await instrumentFn('cdpBatchResolve.getRealtimeCohortMemberPage', () =>
                        this.realtimeCohortAudience.getMemberPage(
                            realtimeCohort.teamId,
                            realtimeCohort.id,
                            state.cursor
                        )
                    )
                } else if (state.audienceSnapshot?.ready) {
                    const snapshotPage = await instrumentFn('cdpBatchResolve.getAudienceSnapshotPage', () =>
                        this.hogFlowBatchPersonQueryService.getAudienceSnapshotPage(
                            team,
                            state.batchJobId,
                            state.cursor
                        )
                    )
                    page = {
                        ids: snapshotPage.users_affected,
                        cursor: snapshotPage.cursor,
                        has_more: snapshotPage.has_more,
                    }
                } else {
                    await this.transitionToFailedTerminal(
                        job,
                        state,
                        'audience_query_failed',
                        state.totalEnqueued > 0
                            ? `This run has no stored audience, so it stopped after enrolling ${state.totalEnqueued} people. Starting it again can send to them a second time.`
                            : 'This run has no stored audience. Start the run again.'
                    )
                    return
                }
            }
        } catch (err) {
            counterBatchHogFlowResolverPagesProcessed.labels({ outcome: 'fetch_failure' }).inc()
            const nextAttempts = state.attempts + 1
            if (nextAttempts >= MAX_RESOLVER_ATTEMPTS) {
                logger.error(
                    '🔴',
                    `${this.name} - page fetch failed permanently after ${MAX_RESOLVER_ATTEMPTS} attempts`,
                    {
                        batchJobId: state.batchJobId,
                        cursor: state.cursor,
                        pagesProcessed: state.pagesProcessed,
                        error: serializeError(err),
                    }
                )
                await this.transitionToFailedTerminal(job, state, 'fetch_failure', audienceFailureReason(err))
                return
            }
            logger.warn('⚠️', `${this.name} - page fetch failed, will retry`, {
                batchJobId: state.batchJobId,
                cursor: state.cursor,
                pagesProcessed: state.pagesProcessed,
                attempts: nextAttempts,
                error: serializeError(err),
            })
            const retryState: BatchResolverState = { ...state, attempts: nextAttempts }
            await job.reschedule({
                scheduledAt: new Date(Date.now() + RETRY_BACKOFF_MS),
                state: serializeResolverState(retryState),
            })
            return
        }

        const remainingBudget = Math.max(0, state.maxAudienceSize - state.totalEnqueued)
        const eligibleIds = page.ids.slice(0, remainingBudget)
        const pageTruncated = eligibleIds.length < page.ids.length

        const defaultVariables = mergeDefaultVariables(hogFlow.variables, state.variables)
        const builtInvocations: CyclotronJobInvocationHogFlow[] = eligibleIds.map((id) =>
            isAccountAudience
                ? buildAccountHogFlowInvocation({
                      siteUrl: this.config.SITE_URL,
                      parentRunId: state.batchJobId,
                      team,
                      hogFlow,
                      externalId: id,
                      groupType: page.accountGroupType ?? '',
                      defaultVariables,
                  })
                : buildHogFlowInvocation({
                      siteUrl: this.config.SITE_URL,
                      parentRunId: state.batchJobId,
                      team,
                      hogFlow,
                      personId: id,
                      defaultVariables,
                  })
        )

        const { masked, notMasked, release } = await this.hogMasker.filterByMasking(builtInvocations)

        for (const invocation of notMasked) {
            this.invocationResultsService.invocationResultsRowsService.queueLifecycleRow(invocation, 'running')
        }

        const children: CyclotronV2JobInit[] = notMasked.map((invocation) => invocationToV2JobInit(invocation))

        const newState: BatchResolverState = {
            ...state,
            cursor: page.cursor,
            totalEnqueued: state.totalEnqueued + eligibleIds.length,
            pagesProcessed: state.pagesProcessed + 1,
            attempts: 0,
        }
        if (!page.has_more || pageTruncated) {
            newState.pendingTerminal = 'completed'
        }

        let checkIn: { newJobIds: string[]; cancelRequested?: boolean }
        try {
            checkIn = await job.bulkCreateAndCheckIn({
                newJobs: children,
                selfDisposition: {
                    kind: 'reschedule',
                    scheduledAt: new Date(),
                    state: serializeResolverState(newState),
                },
            })
        } catch (err) {
            await release()
            this.invocationResultsService.invocationResultsRowsService.dropQueuedRowsFor(
                notMasked.map((invocation) => invocation.id)
            )
            throw err
        }

        if (checkIn.cancelRequested) {
            await release()
            this.invocationResultsService.invocationResultsRowsService.dropQueuedRowsFor(
                notMasked.map((invocation) => invocation.id)
            )
            await this.cancelResolverJob(job)
            return
        }

        if (masked.length) {
            this.hogFunctionMonitoringService.queueAppMetrics(
                masked.map((item) => ({
                    team_id: item.teamId,
                    app_source_id: item.functionId,
                    metric_kind: 'other',
                    metric_name: 'masked',
                    count: 1,
                    app_source_version: { id: item.hogFlow.id, version: item.hogFlow.version },
                })),
                'hog_flow'
            )
        }

        this.hogFunctionMonitoringService.queueAppMetrics(
            notMasked.map((invocation) => ({
                team_id: invocation.teamId,
                app_source_id: invocation.parentRunId ?? hogFlow.id,
                metric_kind: 'other' as const,
                metric_name: 'triggered' as const,
                count: 1,
                app_source_version: { id: hogFlow.id, version: hogFlow.version },
            })),
            'hog_flow'
        )

        if (pageTruncated) {
            this.recordTruncatedRunAfterCommit(newState)
        }

        counterBatchHogFlowResolverPagesProcessed.labels({ outcome: 'success' }).inc()

        logger.info(
            '📝',
            `${this.name} - processed page for batch ${state.batchJobId}: ${children.length} ${isAccountAudience ? 'accounts' : 'persons'} enqueued, ${masked.length} masked (${newState.totalEnqueued} total resolved, ${newState.pagesProcessed} pages)`
        )
    }

    private recordTruncatedRunAfterCommit(state: BatchResolverState): void {
        this.emitTruncationLog(state)
        this.hogFunctionMonitoringService.queueAppMetrics(
            [
                {
                    team_id: state.teamId,
                    app_source_id: state.batchJobId,
                    metric_kind: 'other',
                    metric_name: 'audience_truncated',
                    count: 1,
                },
            ],
            'hog_flow'
        )
    }

    private emitSkippedTestAccountFiltersLog(state: BatchResolverState, skippedKeys: string[]): void {
        if (skippedKeys.length === 0) {
            return
        }
        const filters =
            skippedKeys.length === 1
                ? '1 test account filter that only applies'
                : `${skippedKeys.length} test account filters that only apply`
        this.hogFunctionMonitoringService.queueLogs(
            [
                {
                    team_id: state.teamId,
                    log_source: 'hog_flow',
                    log_source_id: state.batchJobId,
                    instance_id: state.batchJobId,
                    ...logEntry(
                        'info',
                        `This run left out ${filters} to events, not people: ${skippedKeys.join(', ')}`
                    ),
                },
            ],
            'hog_flow'
        )
    }

    private emitTruncationLog(state: BatchResolverState): void {
        counterBatchHogFlowAudienceTruncated.labels({ hog_flow_id: state.hogFlowId }).inc()
        const message = `This batch reached its audience limit of ${state.maxAudienceSize}. The rest of the audience did not receive this workflow.`
        logger.warn('⚠️', `${this.name} - audience truncated`, {
            batchJobId: state.batchJobId,
            totalEnqueued: state.totalEnqueued,
            maxAudienceSize: state.maxAudienceSize,
        })
        this.hogFunctionMonitoringService.queueLogs(
            [
                {
                    team_id: state.teamId,
                    log_source: 'hog_flow',
                    log_source_id: state.batchJobId,
                    instance_id: state.batchJobId,
                    ...logEntry('warn', message),
                },
            ],
            'hog_flow'
        )
    }

    private async transitionToTruncatedTerminal(job: CyclotronV2DequeuedJob, state: BatchResolverState): Promise<void> {
        const newState: BatchResolverState = {
            ...state,
            pendingTerminal: 'completed',
            attempts: 0,
        }
        await job.reschedule({ scheduledAt: new Date(), state: serializeResolverState(newState) })
        this.recordTruncatedRunAfterCommit(state)
    }

    private async transitionToFailedTerminal(
        job: CyclotronV2DequeuedJob,
        state: BatchResolverState,
        reason: BatchResolverFailureReason,
        reasonMessage: string
    ): Promise<void> {
        logger.warn('⚠️', `${this.name} - batch ${state.batchJobId} failing: ${reasonMessage}`, {
            teamId: state.teamId,
            hogFlowId: state.hogFlowId,
            batchJobId: state.batchJobId,
            reason,
        })
        this.hogFunctionMonitoringService.queueLogs(
            [
                {
                    team_id: state.teamId,
                    log_source: 'hog_flow',
                    log_source_id: state.batchJobId,
                    instance_id: state.batchJobId,
                    ...logEntry('error', `Batch resolver failed: ${reasonMessage}`),
                },
            ],
            'hog_flow'
        )

        const newState: BatchResolverState = {
            ...state,
            pendingTerminal: 'failed',
            terminalReason: reason,
            attempts: 0,
        }
        await job.reschedule({ scheduledAt: new Date(), state: serializeResolverState(newState) })
    }

    private async processTerminalWrite(job: CyclotronV2DequeuedJob, state: BatchResolverState): Promise<void> {
        if (!state.pendingTerminal) {
            await job.fail()
            return
        }

        try {
            await this.putBatchJobStatus(state.teamId, state.batchJobId, state.pendingTerminal)
        } catch (err) {
            counterBatchHogFlowResolverPagesProcessed.labels({ outcome: 'terminal_write_failure' }).inc()
            const nextAttempts = state.attempts + 1
            if (nextAttempts >= MAX_RESOLVER_ATTEMPTS) {
                counterBatchHogFlowResolverJobs.labels({ outcome: 'failed', reason: 'terminal_write_failure' }).inc()
                logger.error(
                    '🔴',
                    `${this.name} - terminal status write failed permanently after ${MAX_RESOLVER_ATTEMPTS} attempts; failing job`,
                    {
                        batchJobId: state.batchJobId,
                        pendingTerminal: state.pendingTerminal,
                        error: serializeError(err),
                    }
                )
                await job.fail()
                return
            }
            logger.warn('⚠️', `${this.name} - terminal status write failed, will retry`, {
                batchJobId: state.batchJobId,
                pendingTerminal: state.pendingTerminal,
                attempts: nextAttempts,
                error: serializeError(err),
            })
            const retryState: BatchResolverState = { ...state, attempts: nextAttempts }
            await job.reschedule({
                scheduledAt: new Date(Date.now() + RETRY_BACKOFF_MS),
                state: serializeResolverState(retryState),
            })
            return
        }

        counterBatchHogFlowResolverJobs
            .labels({
                outcome: state.pendingTerminal === 'completed' ? 'completed' : 'failed',
                reason: state.pendingTerminal === 'completed' ? '' : (state.terminalReason ?? ''),
            })
            .inc()

        await job.ack()
        logger.info('✅', `${this.name} - batch ${state.batchJobId} → ${state.pendingTerminal}`, {
            teamId: state.teamId,
            hogFlowId: state.hogFlowId,
            reason: state.terminalReason,
            totalEnqueued: state.totalEnqueued,
            pagesProcessed: state.pagesProcessed,
        })
    }

    private async putBatchJobStatus(teamId: number, batchJobId: string, status: 'completed' | 'failed'): Promise<void> {
        const urlPath = `/api/projects/${teamId}/internal/hog_flows/batch_jobs/${batchJobId}/status` as const

        const { fetchResponse, fetchError } = await this.internalFetchService.fetch({
            urlPath,
            fetchParams: {
                method: 'PUT',
                body: JSON.stringify({ status }),
                timeoutMs: 10_000,
            },
        })

        if (fetchError) {
            throw fetchError
        }
        if (!fetchResponse) {
            throw new Error('Empty response from Django')
        }
        if (fetchResponse.status !== 200) {
            const errorText = await fetchResponse.text()
            throw new Error(`Django returned ${fetchResponse.status}: ${errorText}`)
        }
    }
}

function mergeDefaultVariables(
    hogFlowVariables: Array<{ key: string; default?: unknown }> | undefined | null,
    runOverrides: Record<string, unknown>
): Record<string, unknown> {
    const defaults: Record<string, unknown> = {}
    for (const variable of hogFlowVariables ?? []) {
        defaults[variable.key] = variable.default ?? null
    }
    return { ...defaults, ...runOverrides }
}

export function buildAccountHogFlowInvocation(params: {
    siteUrl: string
    parentRunId: string
    team: Team
    hogFlow: HogFlow
    externalId: string
    groupType: string
    defaultVariables: Record<string, unknown>
}): CyclotronJobInvocationHogFlow {
    const invocationGlobals = convertAccountBatchHogFlowRequestToHogFunctionInvocationGlobals({
        team: params.team,
        externalId: params.externalId,
        groupType: params.groupType,
        siteUrl: params.siteUrl,
    })

    const filterGlobals = convertToHogFunctionFilterGlobal(invocationGlobals)

    return {
        id: new UUIDT().toString(),
        state: {
            event: invocationGlobals.event,
            accountAudience: true,
            actionStepCount: 0,
            customerTaskIdempotencyVersion: 1,
            variables: params.defaultVariables,
            flowVersion: params.hogFlow.version,
            ...(hasSensitiveMessageStep(params.hogFlow) ? { sensitive: true } : {}),
        },
        teamId: params.team.id,
        functionId: params.hogFlow.id,
        hogFlow: params.hogFlow,
        parentRunId: params.parentRunId,
        filterGlobals,
        queue: 'hogflow' as const,
        queuePriority: 1,
        queueScheduledAt: DateTime.now(),
    }
}

function buildHogFlowInvocation(params: {
    siteUrl: string
    parentRunId: string
    team: Team
    hogFlow: HogFlow
    personId: string
    defaultVariables: Record<string, unknown>
}): CyclotronJobInvocationHogFlow {
    const invocationGlobals = convertBatchHogFlowRequestToHogFunctionInvocationGlobals({
        team: params.team,
        personId: params.personId,
        siteUrl: params.siteUrl,
    })

    const filterGlobals = convertToHogFunctionFilterGlobal(invocationGlobals)

    return {
        id: new UUIDT().toString(),
        state: {
            event: invocationGlobals.event,
            personId: params.personId,
            actionStepCount: 0,
            customerTaskIdempotencyVersion: 1,
            variables: params.defaultVariables,
            flowVersion: params.hogFlow.version,
            ...(hasSensitiveMessageStep(params.hogFlow) ? { sensitive: true } : {}),
        },
        teamId: params.team.id,
        functionId: params.hogFlow.id,
        hogFlow: params.hogFlow,
        parentRunId: params.parentRunId,
        person: invocationGlobals.person,
        filterGlobals,
        queue: 'hogflow' as const,
        queuePriority: 1,
        queueScheduledAt: DateTime.now(),
    }
}
