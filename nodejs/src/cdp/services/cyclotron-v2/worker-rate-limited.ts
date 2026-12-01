import { logger } from '~/common/utils/logger'

import { CyclotronV2BatchLimit, CyclotronV2WorkerConfig } from './types'
import { CyclotronV2DequeuedJob } from './types'
import { CyclotronV2Worker, consumerLoopErrorsCounter, pollsCounter } from './worker'

export class CyclotronV2RateLimitedWorker extends CyclotronV2Worker {
    constructor(
        config: CyclotronV2WorkerConfig,
        private readonly getBatchLimit: (requested: number) => Promise<CyclotronV2BatchLimit | undefined>
    ) {
        super(config)
    }

    protected override async runConsumerLoop(
        processBatch: (jobs: CyclotronV2DequeuedJob[]) => Promise<void>
    ): Promise<void> {
        while (this.isConsuming) {
            try {
                this.lastPollTime = new Date()

                const visibleRows = await this.countWork(this.batchMaxSize)
                if (visibleRows === 0) {
                    pollsCounter.labels({ queue: this.queueName, outcome: 'empty' }).inc()
                    await this.backOff()
                    continue
                }

                const decision = await this.getBatchLimit(visibleRows)
                if (decision && decision.limit === 0) {
                    pollsCounter.labels({ queue: this.queueName, outcome: 'throttled' }).inc()
                    this.resetBackOff()
                    await this.sleepUntilStopped(decision.sleepMs ?? this.pollDelayMs)
                    continue
                }
                const effectiveLimit = decision ? Math.min(decision.limit, this.batchMaxSize) : this.batchMaxSize

                const rows = this.fairDequeue
                    ? await this.fairDequeueJobs(effectiveLimit)
                    : await this.dequeueJobs(effectiveLimit)

                await this.handleDequeuedRows(rows, processBatch)
            } catch (err) {
                consumerLoopErrorsCounter.labels({ queue: this.queueName }).inc()
                logger.error('CyclotronV2RateLimitedWorker consumer loop error', { error: String(err) })
                await this.backOff()
            }
        }
    }
}
