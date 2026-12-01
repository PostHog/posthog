import { Counter } from 'prom-client'

import { getExternalRequestConfig } from '~/common/config'
import { RedisV2 } from '~/common/redis/redis-v2'

export type ConnectionRateLimiterOptions = {
    perSecond: number
    burst: number
    // A slow Redis must not hold up new connections, so past this every connection goes through.
    redisDeadlineMs?: number
}

const unavailableCounter = new Counter({
    name: 'node_request_connection_rate_limiter_unavailable_total',
    help: 'New connections let through without a limit check because Redis did not answer in time',
})

// Each new connection holds one of ~55,000 NAT ports per destination IP for a while after it closes. The budget lives
// in Redis because a per-pod budget grows with the pod count and the NAT's ports do not.
export class ConnectionRateLimiter {
    private queued: { key: string; cost: number; resolve: (paid: boolean | null) => void }[] = []
    private flushing = false

    constructor(
        private readonly redis: RedisV2,
        private readonly options: ConnectionRateLimiterOptions
    ) {}

    // A negative cost hands tokens back. null means Redis did not answer, so the connection goes through unpaid.
    // The pool lets only a few calls wait for a client, so a burst of separate checks would mostly fail open. Checks
    // share one pipeline instead, and only one pipeline is in flight: checks made meanwhile go in the next.
    tryTake(keys: string[], cost = 1): Promise<(boolean | null)[]> {
        return Promise.all(
            keys.map(
                (key) =>
                    new Promise<boolean | null>((resolve) => {
                        this.queued.push({ key, cost, resolve })
                        this.scheduleFlush()
                    })
            )
        )
    }

    private scheduleFlush(): void {
        if (!this.flushing && this.queued.length > 0) {
            this.flushing = true
            setImmediate(() => void this.flush())
        }
    }

    private async flush(): Promise<void> {
        const batch = this.queued
        this.queued = []
        // A busy worker's event loop lags past 100ms, so a shorter deadline drops most replies that Redis sent in time.
        const { perSecond, burst, redisDeadlineMs = 500 } = this.options
        const now = Math.round(Date.now() / 1000)
        const ttlSeconds = Math.ceil(burst / perSecond) + 60
        // failOpen does not cover a pool that cannot hand out a client in time, so that error is caught here.
        const res = await this.redis
            .usePipeline(
                { name: 'connection-rate-limiter', failOpen: true, deadlineMs: redisDeadlineMs },
                (pipeline) => {
                    for (const { key, cost } of batch) {
                        pipeline.checkRateLimitV2(
                            `@posthog/new-connections/${key}`,
                            now,
                            cost,
                            burst,
                            perSecond,
                            ttlSeconds
                        )
                    }
                }
            )
            .catch(() => null)
        // The script returns -1 when the bucket could not pay, and 0 when it paid its last token.
        batch.forEach(({ resolve }, index) => {
            const [error, result] = res?.[index] ?? [null, null]
            if (error !== null || !Array.isArray(result)) {
                unavailableCounter.inc()
                resolve(null)
                return
            }
            resolve(Number(result[1]) >= 0)
        })
        this.flushing = false
        this.scheduleFlush()
    }
}

let installed: ConnectionRateLimiter | null = null

// Lives here rather than in request.ts, which many tests mock whole, so CDP startup can call it under those mocks.
export function limitNewConnectionsWith(redis: RedisV2 | null, redisDeadlineMs?: number): void {
    const config = getExternalRequestConfig()
    const perSecond = config.EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_PER_SECOND
    installed =
        redis && perSecond > 0
            ? new ConnectionRateLimiter(redis, {
                  perSecond,
                  burst: config.EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_BURST,
                  redisDeadlineMs,
              })
            : null
}

export function installedConnectionRateLimiter(): ConnectionRateLimiter | null {
    return installed
}
