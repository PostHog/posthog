import { CODES, Message } from 'node-rdkafka'
import { Counter } from 'prom-client'

import type { CommonConfig } from '~/common/config'
import { RedisV2, createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'
import { logger } from '~/common/utils/logger'

import type { CdpConfig } from '../../config'

export type CrashGuardMode = 'off' | 'shadow' | 'enforce'

const batchAttemptsMarked = new Counter({
    name: 'cdp_batch_attempts_marked_total',
    help: 'Partitions of a consumed batch counted in Valkey, by outcome. new is a first attempt, repeat retries a batch that did not finish, unavailable ran without a count.',
    labelNames: ['group', 'outcome'],
})

const batchesDiverted = new Counter({
    name: 'cdp_batch_diverted_total',
    help: 'Partitions of a batch that crashed the worker CDP_BATCH_QUARANTINE_MAX_ATTEMPTS times. In shadow mode the batch is processed anyway. In the dead letter consumer group, cdp-cyclotron-hogdlq-consumer, it counts quarantined batches.',
    labelNames: ['group', 'mode'],
})

const batchAttemptsUncounted = new Counter({
    name: 'cdp_batch_attempts_uncounted_total',
    help: 'Partitions whose attempt was taken back because the batch failed on an unavailable dependency or its background task outlived the guard timeout.',
    labelNames: ['group'],
})

const setAsideCeilingReached = new Counter({
    name: 'cdp_batch_set_aside_ceiling_reached_total',
    help: 'Flagged partitions the guard did not set aside, because more partitions of the group were flagged within the key TTL than CDP_BATCH_QUARANTINE_MAX_FLAGGED_PARTITIONS allows. The worker keeps crashing on them.',
    labelNames: ['group', 'mode'],
})

export type CrashGuardValkeyConfig = Pick<
    CdpConfig,
    | 'CDP_VALKEY_HOST'
    | 'CDP_VALKEY_PORT'
    | 'CDP_VALKEY_PASSWORD'
    | 'CDP_VALKEY_TLS'
    | 'CDP_BATCH_QUARANTINE_VALKEY_TIMEOUT_MS'
> &
    Pick<CommonConfig, 'REDIS_POOL_MAX_SIZE'>

export function positiveInteger<C extends object>(config: C, name: keyof C & string): number {
    const value: unknown = config[name]
    if (typeof value !== 'number' || !Number.isInteger(value) || value < 1) {
        throw new Error(`${name} must be a positive integer, got "${value}"`)
    }
    return value
}

export function createCrashGuardValkeyPool(config: CrashGuardValkeyConfig): RedisV2 {
    positiveInteger(config, 'CDP_BATCH_QUARANTINE_VALKEY_TIMEOUT_MS')
    return createRedisV2PoolFromConfig({
        connection: {
            url: config.CDP_VALKEY_HOST,
            options: {
                port: config.CDP_VALKEY_PORT,
                password: config.CDP_VALKEY_PASSWORD,
                tls: config.CDP_VALKEY_TLS ? {} : undefined,
                commandTimeout: config.CDP_BATCH_QUARANTINE_VALKEY_TIMEOUT_MS,
                enableOfflineQueue: false,
            },
            name: 'cdp-batch-attempts',
            exitOnRepeatedErrors: false,
        },
        poolMinSize: 0,
        poolMaxSize: config.REDIS_POOL_MAX_SIZE,
        discardStalledClients: true,
        acquireTimeoutMillis: config.CDP_BATCH_QUARANTINE_VALKEY_TIMEOUT_MS,
    })
}

export function parseCrashGuardMode(value: string): CrashGuardMode {
    const mode = value.trim().toLowerCase()
    if (mode !== 'off' && mode !== 'shadow' && mode !== 'enforce') {
        throw new Error(`CDP_BATCH_QUARANTINE_MODE must be off, shadow or enforce, got "${value}"`)
    }
    return mode
}

export type CrashGuardSettings = {
    valkey: RedisV2
    mode: Exclude<CrashGuardMode, 'off'>
    maxAttempts: number
    keyTtlSeconds: number
    maxFlaggedPartitions: number
    backgroundTaskTimeoutMs: number
}

type CrashGuardConfig = CrashGuardValkeyConfig &
    Pick<
        CdpConfig,
        | 'CDP_BATCH_QUARANTINE_MODE'
        | 'CDP_BATCH_QUARANTINE_MAX_ATTEMPTS'
        | 'CDP_BATCH_QUARANTINE_KEY_TTL_SECONDS'
        | 'CDP_BATCH_QUARANTINE_MAX_FLAGGED_PARTITIONS'
    > &
    Pick<CommonConfig, 'CONSUMER_BACKGROUND_TASK_TIMEOUT_MS'>

export function createCrashGuardSettings(config: CrashGuardConfig): CrashGuardSettings | null {
    const mode = parseCrashGuardMode(config.CDP_BATCH_QUARANTINE_MODE)
    if (mode === 'off') {
        return null
    }
    const maxAttempts = positiveInteger(config, 'CDP_BATCH_QUARANTINE_MAX_ATTEMPTS')
    const keyTtlSeconds = positiveInteger(config, 'CDP_BATCH_QUARANTINE_KEY_TTL_SECONDS')
    const maxFlaggedPartitions = positiveInteger(config, 'CDP_BATCH_QUARANTINE_MAX_FLAGGED_PARTITIONS')
    const valkeyTimeoutMs = positiveInteger(config, 'CDP_BATCH_QUARANTINE_VALKEY_TIMEOUT_MS')
    const backgroundTaskTimeoutMs =
        positiveInteger(config, 'CONSUMER_BACKGROUND_TASK_TIMEOUT_MS') - 2 * valkeyTimeoutMs - TAKE_BACK_MARGIN_MS
    if (backgroundTaskTimeoutMs < 1) {
        throw new Error(
            `CONSUMER_BACKGROUND_TASK_TIMEOUT_MS must exceed twice CDP_BATCH_QUARANTINE_VALKEY_TIMEOUT_MS plus ${TAKE_BACK_MARGIN_MS}ms, got "${config.CONSUMER_BACKGROUND_TASK_TIMEOUT_MS}"`
        )
    }
    return {
        valkey: createCrashGuardValkeyPool(config),
        mode,
        maxAttempts,
        keyTtlSeconds,
        maxFlaggedPartitions,
        backgroundTaskTimeoutMs,
    }
}

const TAKE_BACK_MARGIN_MS = 1000

export type ConsumedBatch = { backgroundTask: Promise<unknown> }

export type SetAside = (messages: Message[]) => Promise<void>

export const batchAttemptsKey = (group: string, partition: number, start: number): string =>
    `cdp:batch-attempts:${group}:${partition}:${start}`

export const batchSetAsideKey = (group: string, partition: number, start: number): string =>
    `cdp:batch-set-aside:${group}:${partition}:${start}`

export const batchDivertThroughKey = (group: string, partition: number): string =>
    `cdp:batch-divert-through:${group}:${partition}`

export const batchFlaggedPartitionsKey = (group: string): string => `cdp:batch-flagged-partitions:${group}`

type BatchStart = { partition: number; start: number; last: number; messages: number }

type CountedStart = BatchStart & { attempts: number; highestOffset: number; divertThrough: number }

type Diverted = CountedStart & { upTo: number }

const KAFKA_OUTAGE_CODES: ReadonlySet<number> = new Set([
    CODES.ERRORS.ERR__MSG_TIMED_OUT,
    CODES.ERRORS.ERR__TIMED_OUT,
    CODES.ERRORS.ERR__TRANSPORT,
    CODES.ERRORS.ERR__ALL_BROKERS_DOWN,
])

const isDependencyError = (error: unknown): boolean => {
    const { isRetriable, code } = (error ?? {}) as { isRetriable?: unknown; code?: unknown }
    return isRetriable === true || (typeof code === 'number' && KAFKA_OUTAGE_CODES.has(code))
}

const batchStarts = (messages: Message[]): BatchStart[] => {
    const starts = new Map<number, BatchStart>()
    for (const { partition, offset } of messages) {
        const batch = starts.get(partition)
        starts.set(partition, {
            partition,
            start: Math.min(offset, batch?.start ?? offset),
            last: Math.max(offset, batch?.last ?? offset),
            messages: (batch?.messages ?? 0) + 1,
        })
    }
    return [...starts.values()]
}

const COUNT_ATTEMPT_SCRIPT = `
local attempts = redis.call('HINCRBY', KEYS[1], 'attempts', 1)
local highest = tonumber(redis.call('HGET', KEYS[1], 'highest_offset'))
local last = tonumber(ARGV[1])
if highest == nil or last > highest then
    highest = last
    redis.call('HSET', KEYS[1], 'highest_offset', ARGV[1])
end
redis.call('EXPIRE', KEYS[1], ARGV[2])
return {attempts, highest}
`

const UNCOUNT_ATTEMPT_SCRIPT = `
if redis.call('EXISTS', KEYS[1]) == 0 then
    return 0
end
redis.call('HINCRBY', KEYS[1], 'attempts', -1)
redis.call('EXPIRE', KEYS[1], ARGV[1])
return 1
`

const ADMIT_FLAGGED_SCRIPT = `
local admitted = redis.call('SISMEMBER', KEYS[1], ARGV[1]) == 1
if not admitted and redis.call('SCARD', KEYS[1]) < tonumber(ARGV[2]) then
    redis.call('SADD', KEYS[1], ARGV[1])
    admitted = true
end
if not admitted then
    return 0
end
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
`

const RAISE_DIVERT_THROUGH_SCRIPT = `
local through = tonumber(redis.call('GET', KEYS[1]))
if through == nil or tonumber(ARGV[1]) > through then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
else
    redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 1
`

export class CrashGuard {
    constructor(
        private settings: CrashGuardSettings,
        private group: string,
        private setAside: SetAside
    ) {}

    public get mode(): CrashGuardSettings['mode'] {
        return this.settings.mode
    }

    public async run(
        messages: Message[],
        consume: (messages: Message[]) => Promise<ConsumedBatch>
    ): Promise<ConsumedBatch> {
        if (messages.length === 0) {
            return await consume(messages)
        }

        const counted = await this.count(batchStarts(messages))
        const { mode, maxAttempts } = this.settings
        const flagged = counted?.filter((x) => x.attempts > maxAttempts) ?? []
        const admitted = await this.admit(flagged)
        for (const batch of flagged) {
            if (admitted.has(batch.partition)) {
                batchesDiverted.labels(this.group, mode).inc()
                logger.warn(
                    '☠️',
                    mode === 'enforce'
                        ? 'batch crashed the worker repeatedly, setting it aside'
                        : 'batch crashed the worker repeatedly and would be diverted',
                    { group: this.group, mode, ...batch }
                )
            } else {
                setAsideCeilingReached.labels(this.group, mode).inc()
                logger.error('☠️', 'batch crashed the worker repeatedly, but too many partitions are flagged', {
                    group: this.group,
                    mode,
                    maxFlaggedPartitions: this.settings.maxFlaggedPartitions,
                    ...batch,
                })
            }
        }

        const diverted: Diverted[] =
            mode === 'enforce'
                ? (counted ?? []).flatMap((batch) =>
                      admitted.has(batch.partition)
                          ? [{ ...batch, upTo: Infinity }]
                          : batch.divertThrough >= batch.start
                            ? [{ ...batch, upTo: batch.divertThrough }]
                            : []
                  )
                : []
        const upTo = new Map(diverted.map((x) => [x.partition, x.upTo]))
        const isDiverted = (message: Message) => message.offset <= (upTo.get(message.partition) ?? -1)
        const setAsideUpTo = await this.setAsideUpTo(diverted)
        const pending = messages.filter((x) => isDiverted(x) && x.offset > (setAsideUpTo.get(x.partition) ?? -1))
        const uncount = this.uncountOnce(counted)
        if (pending.length > 0) {
            await this.uncountOnDependencyError(uncount, this.setAside(pending))
            await this.markSetAside(diverted, pending)
        }
        const { backgroundTask } = await this.uncountOnDependencyError(
            uncount,
            consume(messages.filter((x) => !isDiverted(x)))
        )
        const done = this.uncountOnDependencyError(uncount, this.uncountOnTimeout(uncount, backgroundTask))

        const cleared = counted?.filter((x) => !(mode === 'enforce' && admitted.has(x.partition)))
        return { backgroundTask: cleared ? done.then(() => this.clear(cleared)) : done }
    }

    private async uncountOnDependencyError<T>(uncount: () => Promise<void>, work: Promise<T>): Promise<T> {
        try {
            return await work
        } catch (error) {
            if (isDependencyError(error)) {
                await uncount()
            }
            throw error
        }
    }

    private uncountOnTimeout<T>(uncount: () => Promise<void>, task: Promise<T>): Promise<T> {
        const timer = setTimeout(() => {
            logger.warn('☠️', 'background task outlived the crash guard timeout, taking back its attempt', {
                group: this.group,
                timeoutMs: this.settings.backgroundTaskTimeoutMs,
            })
            void uncount()
        }, this.settings.backgroundTaskTimeoutMs)
        return task.finally(() => clearTimeout(timer))
    }

    private uncountOnce(counted: CountedStart[] | null): () => Promise<void> {
        let taken: Promise<void> | null = null
        return () => (taken ??= counted ? this.uncount(counted) : Promise.resolve())
    }

    private async uncount(counted: CountedStart[]): Promise<void> {
        try {
            const results = await this.settings.valkey.usePipeline(
                { name: 'cdp-batch-attempts-uncount' },
                (pipeline) => {
                    for (const key of this.keys(counted)) {
                        pipeline.eval(UNCOUNT_ATTEMPT_SCRIPT, 1, key, this.settings.keyTtlSeconds)
                    }
                }
            )
            const failed = results?.find(([error]) => error)
            if (failed) {
                throw failed[0]
            }
            batchAttemptsUncounted.labels(this.group).inc(counted.length)
        } catch (error) {
            logger.warn('☠️', 'could not take back batch attempts after a dependency error', {
                group: this.group,
                error: String(error),
            })
        }
    }

    private async admit(flagged: CountedStart[]): Promise<Set<number>> {
        const admitted = new Set<number>()
        if (flagged.length === 0) {
            return admitted
        }
        try {
            const { valkey, keyTtlSeconds, maxFlaggedPartitions } = this.settings
            const results = await valkey.usePipeline({ name: 'cdp-batch-flagged-admit' }, (pipeline) => {
                for (const { partition } of flagged) {
                    pipeline.eval(
                        ADMIT_FLAGGED_SCRIPT,
                        1,
                        batchFlaggedPartitionsKey(this.group),
                        partition,
                        maxFlaggedPartitions,
                        keyTtlSeconds
                    )
                }
            })
            flagged.forEach(({ partition }, i) => {
                const [error, reply] = results?.[i] ?? [null, 0]
                if (error) {
                    throw error
                }
                if (reply === 1) {
                    admitted.add(partition)
                }
            })
        } catch (error) {
            logger.warn('☠️', 'could not admit flagged partitions, running them', {
                group: this.group,
                error: String(error),
            })
            admitted.clear()
        }
        return admitted
    }

    private async setAsideUpTo(flagged: Diverted[]): Promise<Map<number, number>> {
        const upTo = new Map<number, number>()
        if (flagged.length === 0) {
            return upTo
        }
        try {
            const { valkey, keyTtlSeconds } = this.settings
            const results = await valkey.usePipeline({ name: 'cdp-batch-set-aside-get' }, (pipeline) => {
                for (const { partition, start } of flagged) {
                    pipeline.getex(batchSetAsideKey(this.group, partition, start), 'EX', keyTtlSeconds)
                }
            })
            flagged.forEach(({ partition }, i) => {
                const [error, marker] = results?.[i] ?? [null, null]
                const offset = Number(marker ?? NaN)
                if (!error && Number.isSafeInteger(offset)) {
                    upTo.set(partition, offset)
                }
            })
        } catch (error) {
            logger.warn('☠️', 'could not read the batch set aside markers, setting the batch aside', {
                group: this.group,
                error: String(error),
            })
        }
        return upTo
    }

    private async markSetAside(flagged: Diverted[], setAside: Message[]): Promise<void> {
        const upTo = new Map<number, number>()
        for (const { partition, offset } of setAside) {
            upTo.set(partition, Math.max(offset, upTo.get(partition) ?? offset))
        }
        try {
            const { valkey, keyTtlSeconds } = this.settings
            const results = await valkey.usePipeline({ name: 'cdp-batch-set-aside-set' }, (pipeline) => {
                for (const { partition, start } of flagged.filter((x) => upTo.has(x.partition))) {
                    pipeline.set(
                        batchSetAsideKey(this.group, partition, start),
                        upTo.get(partition)!,
                        'EX',
                        keyTtlSeconds
                    )
                }
                for (const { partition, highestOffset } of flagged.filter((x) => x.upTo === Infinity)) {
                    pipeline.eval(
                        RAISE_DIVERT_THROUGH_SCRIPT,
                        1,
                        batchDivertThroughKey(this.group, partition),
                        highestOffset,
                        keyTtlSeconds
                    )
                }
            })
            const failed = results?.find(([error]) => error)
            if (failed) {
                throw failed[0]
            }
        } catch (error) {
            logger.warn('☠️', 'could not mark the batch set aside', { group: this.group, error: String(error) })
        }
    }

    private keys(starts: BatchStart[]): string[] {
        return starts.map(({ partition, start }) => batchAttemptsKey(this.group, partition, start))
    }

    private async count(starts: BatchStart[]): Promise<CountedStart[] | null> {
        try {
            const { valkey, keyTtlSeconds } = this.settings
            const results = await valkey.usePipeline({ name: 'cdp-batch-attempts-count' }, (pipeline) => {
                for (const batch of starts) {
                    pipeline.eval(COUNT_ATTEMPT_SCRIPT, 1, this.keys([batch])[0], batch.last, keyTtlSeconds)
                    pipeline.get(batchDivertThroughKey(this.group, batch.partition))
                }
            })
            const counted = starts.map((batch, i) => {
                const [error, reply] = results![2 * i]
                const [throughError, through] = results![2 * i + 1]
                if (error || throughError) {
                    throw error ?? throughError
                }
                const [attempts, highestOffset] = reply as [number, number]
                const divertThrough = Number(through ?? NaN)
                return {
                    ...batch,
                    attempts,
                    highestOffset,
                    divertThrough: Number.isSafeInteger(divertThrough) ? divertThrough : -1,
                }
            })
            for (const { attempts } of counted) {
                batchAttemptsMarked.labels(this.group, attempts === 1 ? 'new' : 'repeat').inc()
            }
            return counted
        } catch (error) {
            batchAttemptsMarked.labels(this.group, 'unavailable').inc(starts.length)
            logger.warn('☠️', 'could not count batch attempts, processing the batch without a count', {
                group: this.group,
                error: String(error),
            })
            return null
        }
    }

    private async clear(counted: CountedStart[]): Promise<void> {
        try {
            const results = await this.settings.valkey.usePipeline({ name: 'cdp-batch-attempts-clear' }, (pipeline) => {
                for (const key of this.keys(counted)) {
                    pipeline.del(key)
                }
            })
            const failed = results?.find(([error]) => error)
            if (failed) {
                throw failed[0]
            }
        } catch (error) {
            logger.warn('☠️', 'could not clear batch attempts', { group: this.group, error: String(error) })
        }
    }
}
