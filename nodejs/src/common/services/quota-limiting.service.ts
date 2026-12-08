import Redis from 'ioredis'
import { Counter, Gauge } from 'prom-client'

import type { CommonConfig } from '~/common/config'
import { createRedisPoolFromConfig } from '~/common/utils/db/redis'
import { LazyLoader } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { TeamManager } from '~/common/utils/team-manager'

import { RedisPool } from '../../types'

// subset of resources that we care about in this service
export type QuotaResource =
    | 'events'
    | 'cdp_trigger_events'
    | 'workflow_emails'
    | 'workflow_transactional_emails'
    | 'workflow_push'
    | 'workflow_destinations_dispatched'
    | 'logs_mb_ingested'
    | 'metrics_mb_ingested'

export const QUOTA_LIMITER_CACHE_KEY = '@posthog/quota-limits/'

export const QUOTA_LIMITING_COPY_TIMEOUT_MS = 250

export type QuotaLimitingReadMode = 'disabled' | 'shadow' | 'live'

export type QuotaLimitingCopy = {
    mode: Exclude<QuotaLimitingReadMode, 'disabled'>
    pool: RedisPool
}

export type QuotaLimitingConfig = Pick<
    CommonConfig,
    'QUOTA_LIMITING_REDIS_URL' | 'QUOTA_LIMITING_REDIS_READ_MODE' | 'REDIS_POOL_MAX_SIZE'
>

export interface QuotaLimitedToken {
    token: string
    limitedUntil: number
}

export interface QuotaLimitingResult {
    isLimited: boolean
    limitedUntil?: number
}

type CopyReadError = 'timeout' | 'not_connected' | 'other'

const quotaLimitingCopyReads = new Counter({
    name: 'quota_limiting_copy_reads_total',
    help: 'Quota limit set reads from the copy cache, by result and error kind',
    labelNames: ['resource', 'result', 'error'],
})

const quotaLimitingShadowComparisons = new Counter({
    name: 'quota_limiting_shadow_comparisons_total',
    help: 'Quota limit sets read from shared Redis and compared with the copy cache, by result',
    labelNames: ['resource', 'result'],
})

const quotaLimitingCopyLastSuccess = new Gauge({
    name: 'quota_limiting_copy_last_success_timestamp_seconds',
    help: 'Unix time of the last good quota limit set read from the copy cache',
    labelNames: ['resource'],
})

export class QuotaLimiting {
    private readonly limitedTokensLoader: LazyLoader<Record<string, number>>
    private readonly lastGoodCopyTokens = new Map<string, Record<string, number>>()
    private readonly shadowReadsInFlight = new Set<string>()

    constructor(
        private readonly redisPool: RedisPool,
        private readonly teamManager: TeamManager,
        public readonly copy?: QuotaLimitingCopy
    ) {
        this.limitedTokensLoader = new LazyLoader({
            name: 'quota_limited_tokens',
            loader: async (resources: string[]) => {
                if (copy?.mode === 'live') {
                    return await this.loadLimitedTokensFromCopy(copy.pool, resources)
                }
                return await this.loadLimitedTokensFromRedis(resources)
            },
            refreshAgeMs: 1000 * 60 * 60, // 1 hour cache here - we never need to hard refresh
            refreshBackgroundAgeMs: 1000 * 60, // 1 minute age is more than good enough
        })
    }

    public async isTeamQuotaLimited(teamId: number, resource: QuotaResource): Promise<boolean> {
        const team = await this.teamManager.getTeam(teamId)
        if (!team) {
            return false
        }
        return await this.isTeamTokenQuotaLimited(team.api_token, resource)
    }

    public async isTeamTokenQuotaLimited(teamToken: string, resource: QuotaResource): Promise<boolean> {
        const result = await this.getQuotaLimitedTokens(teamToken, resource)

        return result.isLimited
    }

    private async getQuotaLimitedTokens(teamToken: string, resource: QuotaResource): Promise<QuotaLimitingResult> {
        const now = Date.now()
        const limitedTokens = await this.limitedTokensLoader.get(resource)
        const limitedUntil = limitedTokens?.[teamToken]
        const isLimited = limitedUntil ? limitedUntil > now : false

        return {
            isLimited,
            limitedUntil: isLimited ? limitedUntil : undefined,
        }
    }

    /**
     * Clear the cache for a specific resource
     */
    public clearCache(resource: QuotaResource): void {
        this.limitedTokensLoader.markForRefresh(resource)
    }

    /**
     * Clear all caches
     */
    public clearAllCaches(): void {
        this.limitedTokensLoader.clear()
    }

    /**
     * Load limited tokens from Redis for the given resources
     */
    private async loadLimitedTokensFromRedis(resources: string[]): Promise<Record<string, Record<string, number>>> {
        const now = Date.now() / 1000 // Convert to seconds for Redis comparison
        const results: Record<string, Record<string, number>> = {}

        // NOTE: Load limited tokens for each resource from Redis
        for (const resource of resources) {
            try {
                const redis = await this.redisPool.acquire()
                try {
                    const resourceTokens = await readLimitedTokens(redis, resource, now)

                    results[resource] = resourceTokens

                    logger.debug('[QuotaLimiting] Loaded limited tokens', {
                        resource,
                        tokenCount: Object.keys(resourceTokens).length,
                    })

                    if (this.copy?.mode === 'shadow') {
                        void this.compareWithCopy(this.copy.pool, resource, resourceTokens)
                    }
                } finally {
                    await this.redisPool.release(redis)
                }
            } catch (error) {
                logger.error('[QuotaLimiting] Error loading limited tokens from Redis', {
                    resource,
                    error: error instanceof Error ? error.message : String(error),
                })
                results[resource] = {}
            }
        }

        return results
    }

    private async loadLimitedTokensFromCopy(
        pool: RedisPool,
        resources: string[]
    ): Promise<Record<string, Record<string, number>>> {
        const results: Record<string, Record<string, number>> = {}
        await Promise.all(
            resources.map(async (resource) => {
                const copyTokens = await this.readCopyTokens(pool, resource)
                if (copyTokens) {
                    this.lastGoodCopyTokens.set(resource, copyTokens)
                }
                results[resource] = copyTokens ?? this.lastGoodCopyTokens.get(resource) ?? {}
            })
        )
        return results
    }

    private async compareWithCopy(
        pool: RedisPool,
        resource: string,
        sharedTokens: Record<string, number>
    ): Promise<void> {
        if (this.shadowReadsInFlight.has(resource)) {
            return
        }
        this.shadowReadsInFlight.add(resource)
        try {
            const copyTokens = await this.readCopyTokens(pool, resource)
            if (!copyTokens) {
                quotaLimitingShadowComparisons.labels({ resource, result: 'error' }).inc()
                return
            }
            const now = Date.now()
            const result = sameTokens(tokensLimitedAt(sharedTokens, now), tokensLimitedAt(copyTokens, now))
                ? 'match'
                : 'mismatch'
            quotaLimitingShadowComparisons.labels({ resource, result }).inc()
        } finally {
            this.shadowReadsInFlight.delete(resource)
        }
    }

    /** Resolves to null when the copy fails, and never rejects. */
    private async readCopyTokens(pool: RedisPool, resource: string): Promise<Record<string, number> | null> {
        try {
            const client = await pool.acquire()
            let copyTokens: Record<string, number>
            try {
                copyTokens = await readLimitedTokens(client, resource, Date.now() / 1000)
            } catch (error) {
                // ioredis keeps a command that hit commandTimeout queued until a reply comes, so a client
                // reused on a hung connection piles up commands. Close it instead of returning it to the pool.
                client.disconnect()
                pool.destroy(client).catch(() => undefined)
                throw error
            }
            await pool.release(client)
            quotaLimitingCopyReads.labels({ resource, result: 'success', error: 'none' }).inc()
            quotaLimitingCopyLastSuccess.labels({ resource }).setToCurrentTime()
            return copyTokens
        } catch (error) {
            quotaLimitingCopyReads.labels({ resource, result: 'failure', error: copyReadError(error) }).inc()
            logger.warn('[QuotaLimiting] Error loading limited tokens from the copy cache', {
                resource,
                error: error instanceof Error ? error.message : String(error),
            })
            return null
        }
    }
}

export function createQuotaLimiting(
    config: QuotaLimitingConfig,
    redisPool: RedisPool,
    teamManager: TeamManager
): QuotaLimiting {
    const mode = parseQuotaLimitingReadMode(config)
    logger.info('[QuotaLimiting] Quota limits read mode', { mode })
    if (mode === 'disabled') {
        return new QuotaLimiting(redisPool, teamManager)
    }
    const pool = createRedisPoolFromConfig({
        connection: {
            url: config.QUOTA_LIMITING_REDIS_URL,
            options: {
                commandTimeout: QUOTA_LIMITING_COPY_TIMEOUT_MS,
                // Without the offline queue, a read on a dropped connection fails at once instead of waiting
                // for the reconnect.
                enableOfflineQueue: false,
            },
            name: 'quota-limiting-copy',
            exitOnRepeatedErrors: false,
        },
        poolMinSize: 0,
        poolMaxSize: config.REDIS_POOL_MAX_SIZE,
        acquireTimeoutMillis: QUOTA_LIMITING_COPY_TIMEOUT_MS,
    })
    return new QuotaLimiting(redisPool, teamManager, { mode, pool })
}

function parseQuotaLimitingReadMode(config: QuotaLimitingConfig): QuotaLimitingReadMode {
    const mode = config.QUOTA_LIMITING_REDIS_READ_MODE
    if (mode !== 'disabled' && mode !== 'shadow' && mode !== 'live') {
        logger.error(
            '[QuotaLimiting] QUOTA_LIMITING_REDIS_READ_MODE must be disabled, shadow or live; reading quota limits from shared Redis only',
            { mode }
        )
        return 'disabled'
    }
    if (mode !== 'disabled' && !config.QUOTA_LIMITING_REDIS_URL) {
        logger.error(
            `[QuotaLimiting] QUOTA_LIMITING_REDIS_READ_MODE is ${mode} but QUOTA_LIMITING_REDIS_URL is empty; reading quota limits from shared Redis only`
        )
        return 'disabled'
    }
    if (mode !== 'disabled' && !redisAcceptsUrl(config.QUOTA_LIMITING_REDIS_URL)) {
        logger.error(
            `[QuotaLimiting] QUOTA_LIMITING_REDIS_READ_MODE is ${mode} but QUOTA_LIMITING_REDIS_URL is not a valid Redis URL; reading quota limits from shared Redis only`
        )
        return 'disabled'
    }
    return mode
}

// A URL ioredis rejects makes generic-pool retry the create in a microtask loop that freezes the process.
function redisAcceptsUrl(url: string): boolean {
    try {
        new Redis(url, { lazyConnect: true }).disconnect()
        return true
    } catch {
        return false
    }
}

async function readLimitedTokens(
    redis: Redis.Redis,
    resource: string,
    nowSeconds: number
): Promise<Record<string, number>> {
    const cacheKey = `${QUOTA_LIMITER_CACHE_KEY}${resource}`

    // This matches the Python implementation: zrangebyscore(key, min=now.timestamp(), max="+inf")
    const limitedTokens = await redis.zrangebyscore(cacheKey, nowSeconds, '+inf', 'WITHSCORES')

    const resourceTokens: Record<string, number> = {}

    for (let i = 0; i < limitedTokens.length; i += 2) {
        const token = limitedTokens[i]
        const score = limitedTokens[i + 1]

        if (token && score) {
            resourceTokens[token] = Math.floor(parseFloat(score) * 1000)
        }
    }

    return resourceTokens
}

// ioredis 4 rejects these commands with a plain Error that has no code, so only the message tells them apart.
const COMMAND_TIMEOUT_MESSAGE = 'Command timed out'
const NOT_CONNECTED_MESSAGES = new Set([
    "Stream isn't writeable and enableOfflineQueue options is false",
    'Connection is closed.',
])

function copyReadError(error: unknown): CopyReadError {
    if (!(error instanceof Error)) {
        return 'other'
    }
    // generic-pool swallows a failed connect and rejects the acquire at acquireTimeoutMillis with a TimeoutError,
    // a class it does not export. So an unreachable copy shows up as this error, not as a command timeout.
    if (error.name === 'TimeoutError' || NOT_CONNECTED_MESSAGES.has(error.message)) {
        return 'not_connected'
    }
    if (error.message === COMMAND_TIMEOUT_MESSAGE) {
        return 'timeout'
    }
    return 'other'
}

function tokensLimitedAt(tokens: Record<string, number>, now: number): Set<string> {
    return new Set(
        Object.entries(tokens)
            .filter(([, limitedUntil]) => limitedUntil > now)
            .map(([token]) => token)
    )
}

function sameTokens(left: Set<string>, right: Set<string>): boolean {
    return left.size === right.size && [...left].every((token) => right.has(token))
}
