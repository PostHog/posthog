import { RedisV2 } from '~/common/redis/redis-v2'
import { PluginsServerConfig } from '~/types'

import { CyclotronJobInvocation, CyclotronJobQueueKind } from '../../types'
import { CyclotronV2BatchLimit, CyclotronV2RateLimitedWorker, CyclotronV2Worker } from '../cyclotron-v2'
import { CyclotronV2WorkerConfig } from '../cyclotron-v2/types'
import { RateLimiterService } from '../rate-limiter/rate-limiter.service'
import { CyclotronJobQueuePostgresV2 } from './job-queue-postgres-v2'

export interface RateLimitedQueueOptions {
    limiter: RateLimiterService
    key: string
    capacity: number
    refillPerSecond: number
    throttledPollDelayMs: number
}

export class CyclotronJobQueueRateLimitedPostgresV2 extends CyclotronJobQueuePostgresV2 {
    constructor(
        consumerBatchSize: number,
        config: ConstructorParameters<typeof CyclotronJobQueuePostgresV2>[1],
        private rateLimit: RateLimitedQueueOptions
    ) {
        super(consumerBatchSize, config)
    }

    public override async startAsConsumer(
        queue: CyclotronJobQueueKind,
        consumeBatch: (invocations: CyclotronJobInvocation[]) => Promise<{ backgroundTask: Promise<any> }>
    ): Promise<void> {
        await this.rateLimit.limiter.ping()

        await super.startAsConsumer(queue, consumeBatch)
    }

    protected override createWorker(workerConfig: CyclotronV2WorkerConfig): CyclotronV2Worker {
        return new CyclotronV2RateLimitedWorker(workerConfig, (requested) => this.claimBatchLimit(requested))
    }

    private async claimBatchLimit(requested: number): Promise<CyclotronV2BatchLimit | undefined> {
        const claimRequested = Math.min(requested, this.rateLimit.capacity)
        const granted = await this.rateLimit.limiter.claimUpTo({
            key: this.rateLimit.key,
            requested: claimRequested,
            capacity: this.rateLimit.capacity,
            refillPerSecond: this.rateLimit.refillPerSecond,
        })
        if (granted === 0) {
            return { limit: 0, sleepMs: this.rateLimit.throttledPollDelayMs }
        }
        return { limit: granted }
    }
}

export const SES_GLOBAL_BUCKET_KEY = '@posthog/ses/global'

export function sesRateLimitedQueueOptions(
    config: Pick<
        PluginsServerConfig,
        | 'CDP_SES_RATE_LIMIT_CAPACITY'
        | 'CDP_SES_RATE_LIMIT_REFILL_PER_SECOND'
        | 'CDP_SES_RATE_LIMIT_THROTTLED_POLL_DELAY_MS'
    >,
    sesValkey: RedisV2
): RateLimitedQueueOptions {
    return {
        limiter: new RateLimiterService(sesValkey, { name: 'ses' }),
        key: SES_GLOBAL_BUCKET_KEY,
        capacity: config.CDP_SES_RATE_LIMIT_CAPACITY,
        refillPerSecond: config.CDP_SES_RATE_LIMIT_REFILL_PER_SECOND,
        throttledPollDelayMs: config.CDP_SES_RATE_LIMIT_THROTTLED_POLL_DELAY_MS,
    }
}
