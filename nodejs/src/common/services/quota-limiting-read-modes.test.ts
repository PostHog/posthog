import { register } from 'prom-client'

import { logger } from '~/common/utils/logger'
import { TeamManager } from '~/common/utils/team-manager'
import { waitForExpect } from '~/tests/helpers/expectations'
import { RedisPool } from '~/types'

import {
    QUOTA_LIMITER_CACHE_KEY,
    QUOTA_LIMITING_COPY_TIMEOUT_MS,
    QuotaLimiting,
    QuotaLimitingReadMode,
    QuotaResource,
    createQuotaLimiting,
} from './quota-limiting.service'

// Nothing listens on port 1, so every connection attempt fails.
// nosemgrep: trailofbits.generic.redis-unencrypted-transport.redis-unencrypted-transport
const UNREACHABLE_COPY_URL = 'redis://127.0.0.1:1'
const BOUND_MARGIN_MS = 750

const LIMITED_TOKEN = 'phc_limited'
const OTHER_TOKEN = 'phc_other'

const teamManager = {} as TeamManager

type FakeQuotaStore = {
    pool: RedisPool
    reads: number
    limit: (resource: QuotaResource, token: string) => void
    failReads: () => void
    /** Holds every read until the returned function runs. */
    holdReads: () => () => void
}

const fakeQuotaStore = (): FakeQuotaStore => {
    const sortedSets = new Map<string, Map<string, number>>()
    let failing = false
    let held: Promise<void> | undefined

    const client = {
        zrangebyscore: async (key: string, minScore: number): Promise<string[]> => {
            store.reads++
            await held
            if (failing) {
                throw new Error('Connection is closed.')
            }
            return [...(sortedSets.get(key) ?? new Map<string, number>())]
                .filter(([, score]) => score >= minScore)
                .flatMap(([member, score]) => [member, String(score)])
        },
        disconnect: (): void => undefined,
    }

    const store: FakeQuotaStore = {
        pool: {
            acquire: () => Promise.resolve(client),
            release: () => Promise.resolve(),
            destroy: () => Promise.resolve(),
        } as unknown as RedisPool,
        reads: 0,
        limit: (resource, token) => {
            const key = `${QUOTA_LIMITER_CACHE_KEY}${resource}`
            const members = sortedSets.get(key) ?? new Map<string, number>()
            // Django stores the end of the limit in seconds.
            members.set(token, Math.floor((Date.now() + 60 * 60 * 1000) / 1000))
            sortedSets.set(key, members)
        },
        failReads: () => {
            failing = true
        },
        holdReads: () => {
            let release: () => void = () => undefined
            held = new Promise<void>((resolve) => {
                release = resolve
            })
            return () => {
                held = undefined
                release()
            }
        },
    }
    return store
}

const countsByResult = async (metricName: string, resource: QuotaResource): Promise<Record<string, number>> => {
    const metric = await register.getSingleMetric(metricName)!.get()
    return Object.fromEntries(
        metric.values
            .filter((value) => value.labels.resource === resource)
            .map((value) => [value.labels.result, value.value])
    )
}

const lastCopySuccess = async (resource: QuotaResource): Promise<number | undefined> => {
    const metric = await register.getSingleMetric('quota_limiting_copy_last_success_timestamp_seconds')!.get()
    return metric.values.find((value) => value.labels.resource === resource)?.value
}

const closeCopyPool = async (quotaLimiting: QuotaLimiting): Promise<void> => {
    await quotaLimiting.copy?.pool.drain()
    await quotaLimiting.copy?.pool.clear()
}

describe('QuotaLimiting read modes', () => {
    let shared: FakeQuotaStore
    let copy: FakeQuotaStore

    beforeEach(() => {
        register.resetMetrics()
        shared = fakeQuotaStore()
        copy = fakeQuotaStore()
        shared.limit('events', LIMITED_TOKEN)
        copy.limit('events', LIMITED_TOKEN)
    })

    it.each([
        {
            scenario: 'keeps the last good set when a refresh fails',
            firstReadSucceeds: true,
            limited: true,
            copyReads: { success: 1, failure: 1 },
        },
        {
            scenario: 'answers not limited when the copy never answered',
            firstReadSucceeds: false,
            limited: false,
            copyReads: { failure: 2 },
        },
    ])('live $scenario', async ({ firstReadSucceeds, limited, copyReads }) => {
        const quotaLimiting = new QuotaLimiting(shared.pool, teamManager, { mode: 'live', pool: copy.pool })
        if (!firstReadSucceeds) {
            copy.failReads()
        }
        await quotaLimiting.isTeamTokenQuotaLimited(LIMITED_TOKEN, 'events')

        copy.failReads()
        quotaLimiting.clearCache('events')

        expect(await quotaLimiting.isTeamTokenQuotaLimited(LIMITED_TOKEN, 'events')).toBe(limited)
        expect(shared.reads).toBe(0)
        expect(await countsByResult('quota_limiting_copy_reads_total', 'events')).toEqual(copyReads)
        expect((await lastCopySuccess('events')) !== undefined).toBe(firstReadSucceeds)
    })

    it('live answers within the bound when the copy is unreachable', async () => {
        const quotaLimiting = createQuotaLimiting(
            {
                QUOTA_LIMITING_REDIS_URL: UNREACHABLE_COPY_URL,
                QUOTA_LIMITING_REDIS_READ_MODE: 'live',
                REDIS_POOL_MAX_SIZE: 1,
            },
            shared.pool,
            teamManager
        )
        try {
            const startedAt = performance.now()
            const limited = await quotaLimiting.isTeamTokenQuotaLimited(LIMITED_TOKEN, 'events')
            const elapsedMs = performance.now() - startedAt

            expect({
                limited,
                answeredWithinBound: elapsedMs < QUOTA_LIMITING_COPY_TIMEOUT_MS + BOUND_MARGIN_MS,
            }).toEqual({ limited: false, answeredWithinBound: true })
            expect(shared.reads).toBe(0)
        } finally {
            await closeCopyPool(quotaLimiting)
        }
    })

    it.each([
        { result: 'match', copyLimitsOtherToken: false, copyFails: false },
        { result: 'mismatch', copyLimitsOtherToken: true, copyFails: false },
        { result: 'error', copyLimitsOtherToken: false, copyFails: true },
    ])('shadow answers from shared Redis and counts a $result', async ({ copyLimitsOtherToken, copyFails, result }) => {
        if (copyLimitsOtherToken) {
            copy.limit('events', OTHER_TOKEN)
        }
        if (copyFails) {
            copy.failReads()
        }
        const releaseCopyReads = copy.holdReads()
        const quotaLimiting = new QuotaLimiting(shared.pool, teamManager, { mode: 'shadow', pool: copy.pool })

        const answers = await Promise.all([
            quotaLimiting.isTeamTokenQuotaLimited(LIMITED_TOKEN, 'events'),
            quotaLimiting.isTeamTokenQuotaLimited(OTHER_TOKEN, 'events'),
        ])
        expect({ answers, copyReads: copy.reads }).toEqual({ answers: [true, false], copyReads: 1 })

        releaseCopyReads()
        await waitForExpect(
            async () =>
                expect(await countsByResult('quota_limiting_shadow_comparisons_total', 'events')).toEqual({
                    [result]: 1,
                }),
            1000,
            5
        )
    })

    it.each<{ mode: string; url: string; readMode: QuotaLimitingReadMode; errors: number }>([
        { mode: 'disabled', url: UNREACHABLE_COPY_URL, readMode: 'disabled', errors: 0 },
        { mode: 'shadow', url: UNREACHABLE_COPY_URL, readMode: 'shadow', errors: 0 },
        { mode: 'live', url: UNREACHABLE_COPY_URL, readMode: 'live', errors: 0 },
        { mode: 'Live', url: UNREACHABLE_COPY_URL, readMode: 'disabled', errors: 1 },
        { mode: 'live ', url: UNREACHABLE_COPY_URL, readMode: 'disabled', errors: 1 },
        { mode: 'enabled', url: UNREACHABLE_COPY_URL, readMode: 'disabled', errors: 1 },
        { mode: '', url: UNREACHABLE_COPY_URL, readMode: 'disabled', errors: 1 },
        { mode: 'shadow', url: '', readMode: 'disabled', errors: 1 },
        { mode: 'live', url: '', readMode: 'disabled', errors: 1 },
    ])('read mode "$mode" with url "$url" acts as $readMode', async ({ mode, url, readMode, errors }) => {
        const quotaLimiting = createQuotaLimiting(
            { QUOTA_LIMITING_REDIS_URL: url, QUOTA_LIMITING_REDIS_READ_MODE: mode, REDIS_POOL_MAX_SIZE: 1 },
            shared.pool,
            teamManager
        )
        try {
            const logged = JSON.stringify([
                jest.mocked(logger.info).mock.calls,
                jest.mocked(logger.warn).mock.calls,
                jest.mocked(logger.error).mock.calls,
            ])
            expect({
                readMode: quotaLimiting.copy?.mode ?? 'disabled',
                errors: jest.mocked(logger.error).mock.calls.length,
                loggedTheUrl: url !== '' && logged.includes(url),
            }).toEqual({ readMode, errors, loggedTheUrl: false })
        } finally {
            await closeCopyPool(quotaLimiting)
        }
    })
})
