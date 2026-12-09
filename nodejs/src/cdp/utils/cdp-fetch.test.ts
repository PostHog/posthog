import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { DateTime } from 'luxon'

import { logger } from '~/common/utils/logger'
import { FetchResponse } from '~/common/utils/request'

import {
    cdpTrackedFetch,
    fetchErrorDetail,
    getNextRetryTime,
    parseRetryAfterMs,
    recordRequestOrigins,
} from './cdp-fetch'

describe('fetchErrorDetail', () => {
    // Guards the unpacking of AggregateError causes: undici throws it with an empty message when
    // every connection attempt fails, so falling back to `error.message` alone would turn a
    // diagnosable per-address failure back into an opaque "AggregateError: ".
    it.each([
        [
            'a plain error keeps its message',
            new Error('connect ETIMEDOUT 10.0.0.1:443'),
            'connect ETIMEDOUT 10.0.0.1:443',
        ],
        [
            'an empty-message AggregateError surfaces its causes',
            new AggregateError([
                new Error('connect ECONNREFUSED 1.2.3.4:443'),
                new Error('connect ENETUNREACH ::1:443'),
            ]),
            'connect ECONNREFUSED 1.2.3.4:443; connect ENETUNREACH ::1:443',
        ],
        [
            'an AggregateError with a message appends its causes',
            new AggregateError([new Error('boom')], 'All attempts failed'),
            'All attempts failed (boom)',
        ],
        ['an AggregateError with no causes and no message stays empty', new AggregateError([]), ''],
    ])('%s', (_name, error, expected) => {
        expect(fetchErrorDetail(error)).toBe(expected)
    })
})

describe('recordRequestOrigins', () => {
    const send = (url: string) => cdpTrackedFetch({ url, fetchParams: { method: 'POST' }, templateId: 'template-test' })

    it('records each origin once, without the credentials, path or query of the URL', async () => {
        const origins = new Set<string>()

        await recordRequestOrigins(origins, async () => {
            await send('https://user:secret@example.com/hook?token=abc')
            await send('https://example.com/other')
            await send('http://localhost:8080/path')
        })

        expect([...origins].sort()).toEqual(['http://localhost:8080', 'https://example.com'])
    })

    it('records nothing for a request sent outside a recording', async () => {
        const origins = new Set<string>()
        await recordRequestOrigins(origins, () => Promise.resolve())

        await send('https://example.com/hook')

        expect([...origins]).toEqual([])
    })
})

describe('url scrubbing', () => {
    const url = 'https://discord.example.com:8443/api/webhooks/123/secret-token?wait=true'

    afterEach(() => {
        jest.restoreAllMocks()
        mockFetch.mockReset()
    })

    it('logs and returns the origin of the URL and never its path or query', async () => {
        const warn = jest.spyOn(logger, 'warn').mockImplementation(() => undefined)
        const socketError = Object.assign(new Error(`other side closed while sending to ${url}`), {
            code: 'UND_ERR_SOCKET',
        })
        mockFetch.mockRejectedValueOnce(socketError).mockRejectedValueOnce(socketError)

        const { fetchError } = await cdpTrackedFetch({
            url,
            fetchParams: { method: 'POST' },
            templateId: 'template-discord',
        })

        const retryLog = warn.mock.calls.find(([, message]) => String(message).includes('Connection-level error'))
        expect(retryLog?.[2]).toMatchObject({
            origin: 'https://discord.example.com:8443',
            error: { code: 'UND_ERR_SOCKET' },
        })
        const logged = JSON.stringify(warn.mock.calls) + fetchError?.message + fetchError?.stack
        expect(logged).not.toContain('/api/webhooks')
        expect(logged).not.toContain('secret-token')
        expect(logged).not.toContain('wait=true')
    })

    it('returns a DOMException timeout as the fetch error, with the URL scrubbed', async () => {
        mockFetch.mockRejectedValueOnce(new DOMException(`Timed out sending to ${url}`, 'TimeoutError'))

        const { fetchError } = await cdpTrackedFetch({
            url,
            fetchParams: { method: 'POST' },
            templateId: 'template-discord',
        })

        expect({ name: fetchError?.name, message: fetchError?.message }).toEqual({
            name: 'TimeoutError',
            message: 'Timed out sending to https://discord.example.com:8443',
        })
        expect(fetchError?.stack).not.toContain('secret-token')
    })
})

describe('Retry-After', () => {
    const now = DateTime.fromISO('2025-01-01T00:00:00.000Z', { zone: 'UTC' })

    beforeEach(() => {
        jest.spyOn(Date, 'now').mockReturnValue(now.toMillis())
        jest.spyOn(Math, 'random').mockReturnValue(0.5)
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    describe('parseRetryAfterMs', () => {
        it.each([
            ['delta-seconds', '60', 60_000],
            ['delta-seconds with surrounding spaces', ' 60 ', 60_000],
            ['an HTTP-date', 'Wed, 01 Jan 2025 00:00:45 GMT', 45_000],
            ['an RFC 850 date', 'Wednesday, 01-Jan-25 00:00:45 GMT', 45_000],
            ['an asctime date', 'Wed Jan  1 00:00:45 2025', 45_000],
            ['an HTTP-date on a leap second', 'Wed, 01 Jan 2025 00:00:60 GMT', 60_000],
            ['an asctime date on a leap second', 'Wed Jan  1 00:00:60 2025', 60_000],
            ['a day of delta-seconds, capped', '86400', 300_000],
            ['more delta-seconds than a number holds, capped', '9'.repeat(400), 300_000],
            ['an HTTP-date a day away, capped', 'Thu, 02 Jan 2025 00:00:00 GMT', 300_000],
            ['an unparseable value', 'soon', undefined],
            ['fractional seconds', '1.5', 1_500],
            ['a trailing decimal point', '1.', 1_000],
            ['a leading decimal point', '.5', 500],
            ['a lone decimal point', '.', undefined],
            ['an exponent', '1e3', undefined],
            ['hexadecimal seconds', '0x12c', undefined],
            ['zero seconds', '0', undefined],
            ['negative seconds', '-5', undefined],
            ['a date without a time zone', '12/31/2099', undefined],
            ['an impossible date', 'Mon, 31 Feb 2025 00:00:45 GMT', undefined],
            ['an HTTP-date in the past', 'Tue, 31 Dec 2024 23:59:00 GMT', undefined],
        ])('reads %s', (_name, retryAfter, expected) => {
            const response = { status: 429, headers: { 'retry-after': retryAfter } } as unknown as FetchResponse
            expect(parseRetryAfterMs(response)).toBe(expected)
        })

        it.each([
            ['no response', null],
            ['no header', { status: 429, headers: {} } as unknown as FetchResponse],
        ])('returns undefined for %s', (_name, response) => {
            expect(parseRetryAfterMs(response)).toBeUndefined()
        })
    })

    describe('getNextRetryTime', () => {
        it.each([
            ['no Retry-After keeps the linear backoff', 1, undefined, '2025-01-01T00:00:01.500Z'],
            ['a Retry-After longer than the backoff wins, plus jitter', 1, 60_000, '2025-01-01T00:01:00.500Z'],
            ['a backoff longer than the Retry-After wins', 3, 1_000, '2025-01-01T00:00:03.500Z'],
            ['a Retry-After is bounded by its own cap, not the backoff cap', 1, 300_000, '2025-01-01T00:05:00.000Z'],
        ])('%s', (_name, tries, retryAfterMs, expected) => {
            expect(getNextRetryTime(1000, 30000, tries, retryAfterMs).toISO()).toBe(expected)
        })
    })
})
