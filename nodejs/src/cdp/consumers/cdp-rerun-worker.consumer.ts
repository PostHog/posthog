import { ClickHouseClient, createClient as createClickHouseClient } from '@clickhouse/client'
import https from 'https'
import { Counter } from 'prom-client'

import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'

import { HealthCheckResult, HealthCheckResultError, HealthCheckResultOk, PluginsServerConfig } from '../../types'
import { RERUN_PAGE_ERROR_BACKOFF_MAX_MS, RERUN_QUEUE_NAME, RerunJobState } from '../rerun/rerun-job.types'
import { RerunJobQueues, RerunPaginatorService } from '../rerun/rerun-paginator.service'
import { CyclotronV2Worker } from '../services/cyclotron-v2'
import { CyclotronV2DequeuedJob } from '../services/cyclotron-v2/types'
import { CYCLOTRON_QUEUE_ROLES } from '../types'
import { CdpConsumerBase, CdpConsumerBaseDeps } from './cdp-base.consumer'

const HEARTBEAT_INTERVAL_MS = 10_000

const RERUN_PAGE_DELAY_MS = 500

export function pageRetryDelayMs(consecutiveErrors: number): number {
    if (consecutiveErrors <= 0) {
        return RERUN_PAGE_DELAY_MS
    }
    return Math.min(RERUN_PAGE_DELAY_MS * 2 ** consecutiveErrors, RERUN_PAGE_ERROR_BACKOFF_MAX_MS)
}

const counterRerunJobsAcked = new Counter({
    name: 'cdp_hog_invocation_rerun_jobs_acked_total',
    help: 'Rerun wrapper jobs terminated by the worker, by outcome.',
    labelNames: ['outcome'],
})

export class CdpRerunWorkerConsumer extends CdpConsumerBase<PluginsServerConfig> {
    protected name = 'CdpRerunWorkerConsumer'

    private worker: CyclotronV2Worker | null = null
    private jobQueues: RerunJobQueues
    private paginator: RerunPaginatorService | null = null
    private clickhouseClient: ClickHouseClient | null = null

    constructor(config: PluginsServerConfig, deps: CdpConsumerBaseDeps, jobQueues: RerunJobQueues) {
        super(config, deps)
        this.jobQueues = jobQueues
    }

    override async start(): Promise<void> {
        if (!this.config.CYCLOTRON_NODE_DATABASE_URL) {
            throw new Error('CYCLOTRON_NODE_DATABASE_URL is required for the rerun worker')
        }

        await this.jobQueues.hog_function.startAsProducer()
        await this.jobQueues.hog_flow.startAsProducer()

        const chScheme = this.config.CLICKHOUSE_SECURE ? 'https' : 'http'
        const chPort = this.config.CLICKHOUSE_SECURE ? 8443 : 8123
        this.clickhouseClient = createClickHouseClient({
            url: `${chScheme}://${this.config.CLICKHOUSE_HOST}:${chPort}`,
            username: this.config.CLICKHOUSE_USER,
            password: this.config.CLICKHOUSE_PASSWORD || undefined,
            database: this.config.CLICKHOUSE_DATABASE,
            request_timeout: 60_000,
            max_open_connections: 10,
            ...(this.config.CLICKHOUSE_SECURE
                ? {
                      http_agent: new https.Agent({ rejectUnauthorized: false, keepAlive: true, maxSockets: 10 }), // nosemgrep: problem-based-packs.insecure-transport.js-node.bypass-tls-verification.bypass-tls-verification
                  }
                : {}),
        })

        this.paginator = new RerunPaginatorService(
            this.clickhouseClient,
            this.hogFunctionManager,
            this.hogFlowManager,
            this.invocationResultsService.invocationResultsRowsService,
            this.jobQueues,
            this.invocationResultsService.monitoringService,
            this.config.HOG_INVOCATION_RERUN_MAX_COUNT
        )

        this.worker = new CyclotronV2Worker({
            pool: { dbUrl: this.config.CYCLOTRON_NODE_DATABASE_URL },
            queueName: RERUN_QUEUE_NAME,
            fairDequeueQueues: CYCLOTRON_QUEUE_ROLES.fairDequeueQueues,
            batchMaxSize: this.config.CDP_RERUN_WORKER_BATCH_SIZE,
            pollDelayMs: 1000,
            pollDelayMaxMs: this.config.CDP_CYCLOTRON_BATCH_DELAY_MAX_MS,
            boundedPolls: this.config.CDP_CYCLOTRON_BOUNDED_POLLS,
            releaseWriteRetry: this.config.CDP_CYCLOTRON_RELEASE_WRITE_RETRY,
        })

        await this.worker.connect((jobs) => this.handleBatch(jobs))

        logger.info('🎬', 'CdpRerunWorkerConsumer started', { queue: RERUN_QUEUE_NAME })
    }

    override async stop(): Promise<void> {
        this.isStopping = true
        await this.worker?.disconnect()
        await this.jobQueues.hog_function.stopProducer()
        await this.jobQueues.hog_flow.stopProducer()
        await this.clickhouseClient?.close()
        await this.invocationResultsService.flush()
        await this.invocationResultsService.stop()
    }

    override isHealthy(): HealthCheckResult {
        if (this.isStopping) {
            return new HealthCheckResultError('CdpRerunWorkerConsumer is stopping', {})
        }
        if (!this.worker || !this.worker.isHealthy()) {
            return new HealthCheckResultError('CdpRerunWorkerConsumer worker not healthy', {})
        }
        return new HealthCheckResultOk()
    }

    override get service() {
        return {
            id: 'cdp-rerun-worker',
            onShutdown: () => this.stop(),
            healthcheck: () => this.isHealthy(),
        }
    }

    private async handleBatch(jobs: CyclotronV2DequeuedJob[]): Promise<void> {
        for (const job of jobs) {
            await this.handleJob(job)
        }
    }

    private async handleJob(job: CyclotronV2DequeuedJob): Promise<void> {
        if (!this.paginator) {
            await job.fail()
            return
        }

        const state = this.parseState(job)
        if (!state) {
            logger.error('Rerun job has malformed state — failing', { job_id: job.id })
            counterRerunJobsAcked.labels('malformed').inc()
            await job.fail()
            return
        }

        const heartbeat = setInterval(() => {
            job.heartbeat().catch((e) => {
                logger.warn('Failed to heartbeat rerun job', { job_id: job.id, error: String(e) })
            })
        }, HEARTBEAT_INTERVAL_MS)

        const context = { jobId: job.id, createdAt: job.created }
        try {
            const outcome = await this.paginator.processPage(job.teamId, state, context)
            const nextState = outcome.state

            if (nextState.progress.done) {
                logger.info('🎬', 'Rerun job complete', {
                    job_id: job.id,
                    team_id: job.teamId,
                    queued: nextState.progress.queued,
                    skipped: nextState.progress.skipped,
                })
                counterRerunJobsAcked.labels('done').inc()
                await job.ack()
                return
            }

            await job.reschedule({
                scheduledAt: new Date(Date.now() + pageRetryDelayMs(nextState.progress.consecutive_errors ?? 0)),
                state: Buffer.from(JSON.stringify(nextState)),
            })
        } catch (e) {
            logger.error('Rerun worker error processing job — failing', {
                job_id: job.id,
                error: e instanceof Error ? e.message : String(e),
            })
            captureException(e)
            counterRerunJobsAcked.labels('error').inc()
            await this.paginator?.writeWrapperFailure(job.teamId, state, context, e).catch((logErr) => {
                logger.error('Rerun worker failed to write wrapper failure row', {
                    job_id: job.id,
                    error: logErr instanceof Error ? logErr.message : String(logErr),
                })
            })
            await job.fail()
        } finally {
            clearInterval(heartbeat)
        }
    }

    private parseState(job: CyclotronV2DequeuedJob): RerunJobState | null {
        if (!job.state) {
            return null
        }
        try {
            return parseJSON(job.state.toString('utf8')) as RerunJobState
        } catch {
            return null
        }
    }
}
