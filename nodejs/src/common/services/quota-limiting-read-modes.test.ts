import { AddressInfo, Socket, createServer } from 'net'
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

// nosemgrep: trailofbits.generic.redis-unencrypted-transport.redis-unencrypted-transport
const UNREACHABLE_COPY_URL = 'redis://127.0.0.1:1'
const BOUND_MARGIN_MS = 750
const READY_INFO = 'loading:0'

const LIMITED_TOKEN = 'phc_limited'
const OTHER_TOKEN = 'phc_other'

const teamManager = {} as TeamManager

type FakeQuotaStore = {
    pool: RedisPool
    reads: number
    clients: { released: number; destroyed: number }
    limit: (resource: QuotaResource, token: string) => void
    failReads: (error?: Error) => void
    /** Holds every read until the returned function runs. */
    holdReads: () => () => void
}

const fakeQuotaStore = (): FakeQuotaStore => {
    const sortedSets = new Map<string, Map<string, number>>()
    let readError: Error | undefined
    let held: Promise<void> | undefined

    const client = {
        zrangebyscore: async (key: string, minScore: number): Promise<string[]> => {
            store.reads++
            await held
            if (readError) {
                throw readError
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
            release: () => {
                store.clients.released++
                return Promise.resolve()
            },
            destroy: () => {
                store.clients.destroyed++
                return Promise.resolve()
            },
        } as unknown as RedisPool,
        reads: 0,
        clients: { released: 0, destroyed: 0 },
        limit: (resource, token) => {
            const key = `${QUOTA_LIMITER_CACHE_KEY}${resource}`
            const members = sortedSets.get(key) ?? new Map<string, number>()
            // Django stores the end of the limit in seconds.
            members.set(token, Math.floor((Date.now() + 60 * 60 * 1000) / 1000))
            sortedSets.set(key, members)
        },
        failReads: (error = new Error('Connection is closed.')) => {
            readError = error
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

const countsByLabels = async (
    metricName: string,
    resource: QuotaResource,
    labelNames: string[]
): Promise<Record<string, number>> => {
    const metric = await register.getSingleMetric(metricName)!.get()
    return Object.fromEntries(
        metric.values
            .filter((value) => value.labels.resource === resource)
            .map((value) => [labelNames.map((labelName) => value.labels[labelName]).join('/'), value.value])
    )
}

const copyReadCounts = (resource: QuotaResource): Promise<Record<string, number>> =>
    countsByLabels('quota_limiting_copy_reads_total', resource, ['result', 'error'])

const lastCopySuccess = async (resource: QuotaResource): Promise<number | undefined> => {
    const metric = await register.getSingleMetric('quota_limiting_copy_last_success_timestamp_seconds')!.get()
    return metric.values.find((value) => value.labels.resource === resource)?.value
}

type CopyServer = { url: string; close: () => Promise<void> }

const startUnreachableCopy = (): Promise<CopyServer> =>
    Promise.resolve({ url: UNREACHABLE_COPY_URL, close: () => Promise.resolve() })

const startCopyThatHangsAfterConnecting = async (): Promise<CopyServer> => {
    const sockets = new Set<Socket>()
    const server = createServer((socket) => {
        sockets.add(socket)
        socket.on('close', () => sockets.delete(socket))
        // ioredis sends a command only after INFO reports the server ready. A server that never answers
        // INFO times out in the acquire, so only a ready client reaches the command timeout.
        socket.on('data', (data) => {
            if (data.toString().split('\r\n')[2]?.toLowerCase() === 'info') {
                socket.write(`$${Buffer.byteLength(READY_INFO)}\r\n${READY_INFO}\r\n`)
            }
        })
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    const { port } = server.address() as AddressInfo
    return {
        // nosemgrep: trailofbits.generic.redis-unencrypted-transport.redis-unencrypted-transport
        url: `redis://127.0.0.1:${port}`,
        close: async () => {
            for (const socket of sockets) {
                socket.destroy()
            }
            await new Promise<void>((resolve) => server.close(() => resolve()))
        },
    }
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
            refreshError: new Error('WRONGTYPE Operation against a key holding the wrong kind of value'),
            limited: true,
            copyReads: { 'success/none': 1, 'failure/other': 1 },
            copyClients: { released: 1, destroyed: 1 },
        },
        {
            scenario: 'answers not limited when the copy never answered',
            firstReadSucceeds: false,
            refreshError: undefined,
            limited: false,
            copyReads: { 'failure/not_connected': 2 },
            copyClients: { released: 0, destroyed: 2 },
        },
    ])('live $scenario', async ({ firstReadSucceeds, refreshError, limited, copyReads, copyClients }) => {
        const quotaLimiting = new QuotaLimiting(shared.pool, teamManager, { mode: 'live', pool: copy.pool })
        if (!firstReadSucceeds) {
            copy.failReads()
        }
        await quotaLimiting.isTeamTokenQuotaLimited(LIMITED_TOKEN, 'events')

        copy.failReads(refreshError)
        quotaLimiting.clearCache('events')

        expect(await quotaLimiting.isTeamTokenQuotaLimited(LIMITED_TOKEN, 'events')).toBe(limited)
        expect(shared.reads).toBe(0)
        expect(await copyReadCounts('events')).toEqual(copyReads)
        expect((await lastCopySuccess('events')) !== undefined).toBe(firstReadSucceeds)
        expect(copy.clients).toEqual(copyClients)
    })

    it.each([
        { copyState: 'unreachable', startCopy: startUnreachableCopy, copyRead: 'failure/not_connected' },
        {
            copyState: 'hung after it connects',
            startCopy: startCopyThatHangsAfterConnecting,
            copyRead: 'failure/timeout',
        },
    ])('live answers within the bound when the copy is $copyState', async ({ startCopy, copyRead }) => {
        const copyServer = await startCopy()
        const quotaLimiting = createQuotaLimiting(
            {
                QUOTA_LIMITING_REDIS_URL: copyServer.url,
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
            expect(await copyReadCounts('events')).toEqual({ [copyRead]: 1 })
        } finally {
            await closeCopyPool(quotaLimiting)
            await copyServer.close()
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
                expect(await countsByLabels('quota_limiting_shadow_comparisons_total', 'events', ['result'])).toEqual({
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
        { mode: 'shadow', url: 'rediss://[broken', readMode: 'disabled', errors: 1 },
        { mode: 'live', url: 'rediss://copy:notaport', readMode: 'disabled', errors: 1 },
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
