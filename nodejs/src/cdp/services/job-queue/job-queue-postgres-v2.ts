import { chunk } from 'lodash'
import { Counter, Gauge, Histogram } from 'prom-client'

import type { CommonConfig } from '~/common/config'
import { buildIntegerMatcher } from '~/common/config/matchers'
import { instrumentFn } from '~/common/tracing/tracing-utils'
import { logger } from '~/common/utils/logger'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'

import { HealthCheckResult, HealthCheckResultError, HealthCheckResultOk } from '../../../types'
import { CdpConfig } from '../../config'
import {
    CYCLOTRON_QUEUE_ROLES,
    CyclotronJobInvocation,
    CyclotronJobInvocationResult,
    CyclotronJobQueueKind,
    isEmailQueue,
    queueToStore,
} from '../../types'
import { EncryptedFields } from '../../utils/encryption-utils'
import { settleAllThenThrowFirst } from '../../utils/settle-all'
import {
    CyclotronV2DequeuedJob,
    CyclotronV2JobInit,
    CyclotronV2Manager,
    CyclotronV2Worker,
    countStaleCommit,
} from '../cyclotron-v2'
import {
    StateOpener,
    acceptsPendingWake,
    encodeJob,
    encodeStateColumns,
    v2JobToInvocation,
} from '../cyclotron-v2/job-codec'
import { IDEMPOTENCY_CLAIM_LOCK_TIMEOUT_MS } from '../cyclotron-v2/manager'
import { CyclotronV2IdempotencyKey, CyclotronV2IdempotentClaim, CyclotronV2WorkerConfig } from '../cyclotron-v2/types'
import { DeliveryResult, MessageDelivery, MessageDeliveryAttempt, ProviderCall } from '../messaging/message-delivery'
import { IdempotentInvocation, IdempotentJobQueue } from './job-queue.interface'
import { cdpJobSizeCompressedKb, cdpJobSizeKb, createInvocationSanitizer, observeConsumedBatch } from './shared'

export { acceptsPendingWake, extractActionId, extractDistinctId, extractPersonId } from '../cyclotron-v2/job-codec'

const pendingJobsGauge = new Gauge({
    name: 'cdp_cyclotron_v2_pending_jobs',
    help: 'Number of postgres-v2 jobs currently held in memory awaiting ack/fail/reschedule',
})

const resultWriteFailuresCounter = new Counter({
    name: 'cdp_cyclotron_v2_result_write_failures_total',
    help: 'Batches whose acks, reschedules or new jobs failed to write; dequeued jobs wait for the janitor stall reset',
    labelNames: ['queue'],
})

const jobLatenessHistogram = new Histogram({
    name: 'cdp_cyclotron_job_lateness_seconds',
    help: 'Seconds between a postgres-v2 job becoming due and a worker dequeuing it, counted once the worker releases it, so the outcome is known',
    labelNames: ['queue', 'wait', 'priority', 'outcome'],
    buckets: [0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 180, 300, 900],
})

type PickupOutcome = 'processed' | 'parked'

type Pickup = { queue: string; wait: 'deferred' | 'scheduled'; priority: string; latenessSeconds: number }

export const CONSUMER_STOP_DEADLINE_MS = 25_000

function priorityPersistedOnlyAcrossEmailQueueTransitions(
    invocation: CyclotronJobInvocation,
    fromQueue: string
): number | undefined {
    return isEmailQueue(invocation.queue) || isEmailQueue(fromQueue) ? invocation.queuePriority : undefined
}

async function settleBefore(deadline: number, work: Promise<unknown>): Promise<boolean> {
    let timer: NodeJS.Timeout | undefined
    const passed = new Promise<false>((resolve) => {
        timer = setTimeout(() => resolve(false), Math.max(0, deadline - Date.now()))
    })
    try {
        return await Promise.race([
            work.then(
                () => true,
                () => true
            ),
            passed,
        ])
    } finally {
        clearTimeout(timer)
    }
}

export class CyclotronJobQueuePostgresV2 implements IdempotentJobQueue {
    private manager?: CyclotronV2Manager
    private worker?: CyclotronV2Worker
    private emailDelivery?: MessageDelivery
    private pendingJobs = new Map<string, CyclotronV2DequeuedJob>()
    private pickups = new WeakMap<CyclotronV2DequeuedJob, Pickup>()
    private consumerQueue?: string
    private resultWrites = new PromiseScheduler()
    private stopDeadline?: number
    private sanitizer: ReturnType<typeof createInvocationSanitizer>
    private stateOpener: StateOpener

    constructor(
        // protected — the rate-limited subclass needs this to cap its token
        // claim at the actual batch size we can process (avoids deducting
        // tokens we'd never use).
        protected consumerBatchSize: number,
        private config: Pick<
            CdpConfig,
            | 'CYCLOTRON_NODE_DATABASE_URL'
            | 'CYCLOTRON_SHARD_DEPTH_LIMIT'
            | 'CDP_CYCLOTRON_BATCH_DELAY_MS'
            | 'CDP_CYCLOTRON_BATCH_DELAY_MAX_MS'
            | 'CDP_CYCLOTRON_BOUNDED_POLLS'
            | 'CDP_CYCLOTRON_BOUNDED_FAIR_DEQUEUE'
            | 'CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE'
            | 'CDP_CYCLOTRON_INSERT_PARALLEL_BATCHES'
            | 'CDP_CYCLOTRON_STRIP_PERSON_FROM_STATE_TEAMS'
            | 'CDP_CYCLOTRON_BACKGROUND_DEPTH_CHECK'
            | 'CDP_CYCLOTRON_RELEASE_WRITE_RETRY'
            | 'CDP_EMAIL_DELIVERY_SHADOW_TEAMS'
            | 'CDP_SEALED_STATE_KEYS'
        > &
            Pick<CommonConfig, 'ENCRYPTION_SALT_KEYS'>
    ) {
        this.sanitizer = createInvocationSanitizer(config)
        this.stateOpener = new EncryptedFields(config.CDP_SEALED_STATE_KEYS)
    }

    public async startAsProducer(): Promise<void> {
        if (this.manager) {
            return
        }
        if (!this.config.CYCLOTRON_NODE_DATABASE_URL) {
            throw new Error('Cyclotron V2 database URL not set')
        }

        this.manager = new CyclotronV2Manager({
            pool: { dbUrl: this.config.CYCLOTRON_NODE_DATABASE_URL },
            depthLimit: this.config.CYCLOTRON_SHARD_DEPTH_LIMIT,
            backgroundDepthCheck: this.config.CDP_CYCLOTRON_BACKGROUND_DEPTH_CHECK,
            ...CYCLOTRON_QUEUE_ROLES,
        })
        await this.manager.connect()
    }

    /**
     * Factory hook for the worker. Subclasses override this to plug in a
     * different worker class (e.g. CyclotronV2RateLimitedWorker) without
     * having to reimplement `startAsConsumer`.
     */
    protected createWorker(workerConfig: CyclotronV2WorkerConfig): CyclotronV2Worker {
        return new CyclotronV2Worker(workerConfig)
    }

    public async startAsConsumer(
        queue: CyclotronJobQueueKind,
        consumeBatch: (invocations: CyclotronJobInvocation[]) => Promise<{ backgroundTask: Promise<any> }>
    ): Promise<void> {
        if (!this.config.CYCLOTRON_NODE_DATABASE_URL) {
            throw new Error('Cyclotron V2 database URL not set')
        }

        await this.startAsProducer()

        this.consumerQueue = queue
        this.worker = this.createWorker({
            pool: { dbUrl: this.config.CYCLOTRON_NODE_DATABASE_URL },
            queueName: queue,
            fairDequeueQueues: CYCLOTRON_QUEUE_ROLES.fairDequeueQueues,
            batchMaxSize: this.consumerBatchSize,
            pollDelayMs: this.config.CDP_CYCLOTRON_BATCH_DELAY_MS,
            pollDelayMaxMs: this.config.CDP_CYCLOTRON_BATCH_DELAY_MAX_MS,
            boundedPolls: this.config.CDP_CYCLOTRON_BOUNDED_POLLS,
            boundedFairDequeue: this.config.CDP_CYCLOTRON_BOUNDED_FAIR_DEQUEUE,
            releaseWriteRetry: this.config.CDP_CYCLOTRON_RELEASE_WRITE_RETRY,
            includeEmptyBatches: true,
        })

        const shadowsTeam = buildIntegerMatcher(this.config.CDP_EMAIL_DELIVERY_SHADOW_TEAMS, true)
        this.emailDelivery = new MessageDelivery({
            pool: this.worker.dbPool,
            modeOf: (teamId) => (shadowsTeam(teamId) ? 'shadow' : 'off'),
        })

        await this.worker.connect(async (jobs) => {
            const invocations: CyclotronJobInvocation[] = []
            const now = Date.now()

            for (const job of jobs) {
                this.pendingJobs.set(job.id, job)
                const invocation = v2JobToInvocation(job, this.stateOpener)
                invocations.push(invocation)
                const { wait, dueAt } = dueTimeOf(job, invocation)
                this.pickups.set(job, {
                    queue,
                    wait,
                    priority: String(job.priority),
                    latenessSeconds: Math.max(0, now - dueAt) / 1000,
                })
            }

            pendingJobsGauge.set(this.pendingJobs.size)

            observeConsumedBatch({
                queue,
                source: 'postgres-v2',
                batchSize: invocations.length,
                maxBatchSize: this.consumerBatchSize,
            })

            const { backgroundTask } = await consumeBatch(invocations)
            void this.resultWrites.schedule(backgroundTask)
            void backgroundTask.catch((error) => reportResultWriteFailure(queue, error))

            pendingJobsGauge.set(this.pendingJobs.size)
        })
    }

    public async stopConsumer(): Promise<void> {
        const worker = this.worker
        if (!worker) {
            return
        }
        const deadline = Date.now() + CONSUMER_STOP_DEADLINE_MS
        this.stopDeadline = deadline
        const drained = await settleBefore(
            deadline,
            worker.stopConsuming().then(() => this.drainWrites())
        )
        if (!drained) {
            logger.warn('CyclotronV2 stop deadline passed with work still running; the janitor resets its jobs', {
                writes: this.resultWrites.promises.size,
            })
        }
        if (!(await settleBefore(deadline, worker.disconnect()))) {
            logger.warn('CyclotronV2 stop deadline passed before the pool closed')
        }
        this.worker = undefined
        this.emailDelivery = undefined
    }

    private async drainWrites(): Promise<void> {
        while (this.resultWrites.promises.size > 0) {
            await this.resultWrites.waitForAllSettled()
        }
    }

    private pendingJobOf(invocation: CyclotronJobInvocation): CyclotronV2DequeuedJob | undefined {
        const job = this.pendingJobs.get(invocation.id)
        return !invocation.queueLockId || job?.lockId === invocation.queueLockId ? job : undefined
    }

    private forgetPendingJob(job: CyclotronV2DequeuedJob, outcome: PickupOutcome): void {
        if (this.pendingJobs.get(job.id) === job) {
            this.pendingJobs.delete(job.id)
        }
        const pickup = this.pickups.get(job)
        if (pickup) {
            this.pickups.delete(job)
            const { latenessSeconds, ...labels } = pickup
            jobLatenessHistogram.labels({ ...labels, outcome }).observe(latenessSeconds)
        }
    }

    public async stopProducer(): Promise<void> {
        const manager = this.manager
        if (!manager) {
            return
        }
        this.manager = undefined
        if (this.stopDeadline === undefined) {
            await manager.disconnect()
        } else if (!(await settleBefore(this.stopDeadline, manager.disconnect()))) {
            logger.warn('CyclotronV2 stop deadline passed before the producer pool closed')
        }
    }

    public isHealthy(): HealthCheckResult {
        if (!this.worker) {
            return new HealthCheckResultError('CyclotronV2Worker not initialized', {})
        }
        if (this.worker.isHealthy()) {
            return new HealthCheckResultOk()
        }
        return new HealthCheckResultError('CyclotronV2Worker is not healthy', {})
    }

    public async queueInvocations(
        invocations: CyclotronJobInvocation[],
        options: { overwriteExisting?: boolean; oneInsert?: boolean } = {}
    ): Promise<void> {
        if (invocations.length === 0) {
            return
        }

        if (!this.manager) {
            throw new Error('CyclotronV2Manager not initialized')
        }

        invocations = this.sanitizer.sanitizeInvocations(invocations)

        const jobs = invocations.map((inv) => ({
            ...invocationToV2JobInit(inv),
            overwriteExisting: options.overwriteExisting,
        }))

        try {
            const chunked = options.oneInsert ? [jobs] : chunk(jobs, this.config.CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE)
            if (this.config.CDP_CYCLOTRON_INSERT_PARALLEL_BATCHES) {
                await Promise.all(
                    chunked.map((batch) =>
                        instrumentFn(
                            {
                                key: 'cyclotron_v2.bulk_create_jobs',
                                sendException: false,
                                getLoggingContext: () => ({ batchSize: batch.length, parallel: true }),
                            },
                            () => this.manager!.bulkCreateJobs(batch)
                        )
                    )
                )
            } else {
                for (const batch of chunked) {
                    await instrumentFn(
                        {
                            key: 'cyclotron_v2.bulk_create_jobs',
                            sendException: false,
                            getLoggingContext: () => ({ batchSize: batch.length, parallel: false }),
                        },
                        () => this.manager!.bulkCreateJobs(batch)
                    )
                }
            }
        } catch (e) {
            logger.error('Error creating cyclotron V2 jobs', { error: String(e) })
            throw e
        }
    }

    public async queueInvocationsIdempotently(entries: IdempotentInvocation[]): Promise<CyclotronV2IdempotentClaim[]> {
        if (!this.manager) {
            throw new Error('CyclotronV2Manager not initialized')
        }
        const invocations = this.sanitizer.sanitizeInvocations(entries.map((entry) => entry.invocation))
        return await this.manager.claimJobs(
            invocations.map((invocation, i) => ({
                job: invocationToV2JobInit(invocation),
                fingerprint: entries[i].fingerprint,
                reply: entries[i].reply,
            })),
            { lockTimeoutMs: IDEMPOTENCY_CLAIM_LOCK_TIMEOUT_MS }
        )
    }

    public async findIdempotencyKeys(ids: string[]): Promise<(CyclotronV2IdempotencyKey | null)[]> {
        if (!this.manager) {
            throw new Error('CyclotronV2Manager not initialized')
        }
        return await this.manager.findIdempotencyKeys(ids)
    }

    public async queueInvocationResults(invocationResults: CyclotronJobInvocationResult[]): Promise<void> {
        const sanitizedResults = this.sanitizer.sanitizeResults(invocationResults)

        await settleAllThenThrowFirst(
            sanitizedResults.map(async (result) => {
                const job = this.pendingJobOf(result.invocation)
                if (!job && result.invocation.queueLockId) {
                    countStaleCommit(this.consumerQueue ?? result.invocation.queue, releaseOperationOf(result))
                    logger.warn('Dropped a V2 result because this worker no longer holds its claim', {
                        id: result.invocation.id,
                    })
                    return
                }
                if (!job) {
                    logger.warn('No pending V2 job found for result, creating new job', {
                        id: result.invocation.id,
                    })
                    if (!result.finished && !result.error) {
                        await this.queueInvocations([result.invocation])
                    }
                    return
                }

                try {
                    await this.resultWrites.schedule(this.writeResult(job, result))
                } finally {
                    this.forgetPendingJob(job, result.parked ? 'parked' : 'processed')
                }
            })
        )
    }

    private async writeResult(job: CyclotronV2DequeuedJob, result: CyclotronJobInvocationResult): Promise<void> {
        const operation = releaseOperationOf(result)
        if (operation !== 'reschedule') {
            await job[operation]()
        } else {
            await job.reschedule({
                ...encodeStateColumns(result.invocation),
                scheduledAt: result.invocation.queueScheduledAt?.toJSDate(),
                wakeOnPendingWake: acceptsPendingWake(result.invocation),
                queueName: queueToStore(result.invocation),
                priority: priorityPersistedOnlyAcrossEmailQueueTransitions(result.invocation, job.queueName),
            })
        }
    }

    public async dequeueInvocations(invocations: CyclotronJobInvocation[]): Promise<void> {
        await Promise.all(
            invocations.map(async (inv) => {
                const job = this.pendingJobOf(inv)
                if (job) {
                    try {
                        await this.resultWrites.schedule(job.fail())
                    } finally {
                        this.forgetPendingJob(job, 'processed')
                    }
                }
            })
        )
    }

    public async releaseInvocations(invocations: CyclotronJobInvocation[]): Promise<void> {
        await Promise.all(
            invocations.map(async (inv) => {
                const job = this.pendingJobOf(inv)
                if (job) {
                    try {
                        await this.resultWrites.schedule(job.ack())
                    } finally {
                        this.forgetPendingJob(job, 'processed')
                    }
                }
            })
        )
    }

    public async deferInvocations(
        deferrals: { invocation: CyclotronJobInvocation; scheduledAt: Date }[]
    ): Promise<void> {
        await settleAllThenThrowFirst(
            deferrals.map(async ({ invocation, scheduledAt }) => {
                const job = this.pendingJobOf(invocation)
                if (job) {
                    try {
                        await this.resultWrites.schedule(
                            job.defer({ scheduledAt, state: encodeStateColumns(this.sanitizer.seal(invocation)).state })
                        )
                    } finally {
                        this.forgetPendingJob(job, 'parked')
                    }
                }
            })
        )
    }

    public async deliverEmailOnce(attempt: MessageDeliveryAttempt, call: ProviderCall): Promise<DeliveryResult> {
        return this.emailDelivery
            ? await this.emailDelivery.deliverOnce(attempt, call)
            : { kind: 'attempted', outcome: await call() }
    }

    public async stillOwns(invocation: CyclotronJobInvocation): Promise<boolean> {
        const job = this.pendingJobOf(invocation)
        return job ? await job.stillOwned() : !invocation.queueLockId
    }

    public async heartbeatInvocations(invocations: CyclotronJobInvocation[]): Promise<void> {
        await Promise.all(
            invocations.map(async (inv) => {
                const job = this.pendingJobOf(inv)
                if (!job) {
                    return
                }
                try {
                    await job.heartbeat()
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err)
                    if (message.includes('already released')) {
                        logger.debug('CyclotronV2 heartbeat skipped for released job', { id: inv.id })
                    } else {
                        // Real failure (connection error, pool exhaustion, query timeout) —
                        // surface it so we can act. Don't rethrow: the tick continues for
                        // the other jobs and the interval keeps firing so a transient blip
                        // doesn't kill the batch.
                        logger.warn('CyclotronV2 heartbeat failed', { id: inv.id, error: message })
                    }
                }
            })
        )
    }
}

export function reportResultWriteFailure(queue: string, error: unknown): void {
    resultWriteFailuresCounter.labels({ queue }).inc()
    logger.warn('CyclotronV2 failed to write batch results', { queue, error: String(error) })
}

function dueTimeOf(
    job: CyclotronV2DequeuedJob,
    invocation: CyclotronJobInvocation
): { wait: 'deferred' | 'scheduled'; dueAt: number } {
    const firstDueAt = invocation.queueMetadata?.attachmentDueAt
    return typeof firstDueAt === 'number'
        ? { wait: 'deferred', dueAt: firstDueAt }
        : { wait: 'scheduled', dueAt: job.scheduled.toMillis() }
}

export function invocationToV2JobInit(invocation: CyclotronJobInvocation): CyclotronV2JobInit & { id: string } {
    const init = encodeJob(invocation)
    const sizeKb = (init.state?.length ?? 0) / 1024
    cdpJobSizeKb.labels('postgres-v2').observe(sizeKb)
    cdpJobSizeCompressedKb.labels('postgres-v2').observe(sizeKb)
    return { ...init, id: invocation.id }
}

function releaseOperationOf(result: CyclotronJobInvocationResult): 'fail' | 'cancel' | 'ack' | 'reschedule' {
    if (result.error) {
        return 'fail'
    }
    if (result.canceled) {
        return 'cancel'
    }
    return result.finished ? 'ack' : 'reschedule'
}
