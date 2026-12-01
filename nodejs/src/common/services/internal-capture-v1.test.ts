import { IncomingMessage, Server, createServer } from 'http'
import { AddressInfo } from 'net'
import { register } from 'prom-client'

import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { InternalCaptureEvent } from './internal-capture'
import { CDP_CAPTURE_V1_SDK_INFO, InternalCaptureV1Client, LogGate, toV1Event } from './internal-capture-v1'

type Step = { status?: number; result?: string; details?: string; delayMs?: number; reset?: boolean }

const baseEvent: InternalCaptureEvent = {
    team_id: 1,
    team_token: 'phc_token',
    event: '$workflows_email_sent',
    distinct_id: 'user-1',
    timestamp: '2026-01-01T00:00:00.000Z',
    properties: { $workflow_id: 'wf' },
}

const eventsMetric = async (labels: Record<string, string>): Promise<number> => {
    const metric = await register.getSingleMetric('cdp_capture_v1_events_total')!.get()
    const match = metric.values.find((v) => Object.entries(labels).every(([k, value]) => v.labels[k] === value))
    return match?.value ?? 0
}

describe('InternalCaptureV1Client', () => {
    let server: Server
    let base: string
    let received: { url: string; headers: IncomingMessage['headers']; body: any }[]
    // One answer per request, in order. An empty script answers 200 with an `ok` result.
    let script: Step[]

    beforeEach(async () => {
        received = []
        script = []
        server = createServer((req, res) => {
            const chunks: Buffer[] = []
            req.on('data', (chunk) => chunks.push(chunk))
            req.on('end', () => {
                const body = parseJSON(Buffer.concat(chunks).toString('utf8'))
                received.push({ url: req.url ?? '', headers: req.headers, body })
                const step = script.shift() ?? {}
                if (step.reset) {
                    req.socket.destroy()
                    return
                }
                const uuid = body.batch[0].uuid
                const result = { result: step.result ?? 'ok', ...(step.details ? { details: step.details } : {}) }
                const reply = (): void => {
                    res.writeHead(step.status ?? 200, {
                        'Content-Type': 'application/json',
                        ...(step.result === 'retry' ? { 'Retry-After': '1' } : {}),
                    }).end(JSON.stringify({ results: { [uuid]: result } }))
                }
                if (step.delayMs) {
                    setTimeout(reply, step.delayMs)
                } else {
                    reply()
                }
            })
        })
        await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
        base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
    })

    afterEach(async () => {
        jest.restoreAllMocks()
        await new Promise((resolve) => server.close(resolve))
    })

    const client = (options: { aiUrl?: string; timeoutMs?: number; sleeps?: number[] } = {}): InternalCaptureV1Client =>
        new InternalCaptureV1Client(`${base}/capture`, options.aiUrl ?? base, {
            timeoutMs: options.timeoutMs,
            sleep: (ms) => {
                options.sleeps?.push(ms)
                return Promise.resolve()
            },
        })

    it('posts one event in the internal v1 envelope with the required headers', async () => {
        expect(await client().capture(baseEvent)).toBe('ok')

        expect(received).toHaveLength(1)
        const [{ url, headers, body }] = received
        expect(url).toBe('/i/v1/analytics/events')
        expect(headers).toMatchObject({
            authorization: 'Bearer phc_token',
            'content-type': 'application/json',
            'user-agent': CDP_CAPTURE_V1_SDK_INFO,
            'posthog-sdk-info': 'posthog-cdp/0.1.0',
            'posthog-attempt': '1',
            'posthog-request-id': expect.stringMatching(/^[0-9a-f-]{36}$/),
            'posthog-request-timestamp': expect.any(String),
        })
        expect(body).toEqual({
            created_at: expect.any(String),
            capture_internal: true,
            historical_migration: false,
            batch: [
                {
                    event: '$workflows_email_sent',
                    uuid: expect.stringMatching(/^[0-9a-f-]{36}$/),
                    distinct_id: 'user-1',
                    timestamp: '2026-01-01T00:00:00.000Z',
                    properties: { $workflow_id: 'wf', $geoip_disable: true, capture_internal: true },
                    options: { disable_skew_correction: true },
                },
            ],
        })
    })

    it.each([
        ['an $ai_ event to capture-ai', '$ai_generation', 'ai', '/i/v1/ai/events'],
        ['any other event to capture-analytics', '$exception', 'ai', '/i/v1/analytics/events'],
        ['an $ai_ event to capture-analytics without an AI url', '$ai_generation', '', '/i/v1/analytics/events'],
    ])('sends %s', async (_name, event, aiUrl, path) => {
        await client({ aiUrl: aiUrl === 'ai' ? base : '' }).capture({ ...baseEvent, event })
        expect(received.map((r) => r.url)).toEqual([path])
    })

    describe('retries', () => {
        it.each([
            ['a retry result', { result: 'retry' }, 1000],
            ['a 503', { status: 503 }, expect.any(Number)],
            ['a reset connection', { reset: true }, expect.any(Number)],
        ])('resends after %s with the same body and request id', async (_name, first: Step, delayMs) => {
            script = [first]
            const sleeps: number[] = []
            expect(await client({ sleeps }).capture(baseEvent)).toBe('ok')

            expect(received).toHaveLength(2)
            expect(received[1].body).toEqual(received[0].body)
            expect(received[1].headers['posthog-request-id']).toBe(received[0].headers['posthog-request-id'])
            expect(received.map((r) => r.headers['posthog-attempt'])).toEqual(['1', '2'])
            expect(sleeps).toEqual([delayMs])
            expect(sleeps[0]).toBeLessThanOrEqual(1000)
        })

        it('stops after three attempts', async () => {
            script = [{ status: 503 }, { status: 503 }, { status: 503 }, {}]
            expect(await client().capture(baseEvent)).toBe('failed')
            expect(received).toHaveLength(3)
        })

        it.each([
            ['a 400', { status: 400 }, 'failed'],
            ['a 402', { status: 402 }, 'dropped'],
            ['a drop result', { result: 'drop', details: 'events_over_quota' }, 'dropped'],
            ['a warning result', { result: 'warning', details: 'person_processing_disabled' }, 'warning'],
        ])('does not resend after %s', async (_name, first: Step, expected) => {
            script = [first]
            expect(await client().capture(baseEvent)).toBe(expected)
            expect(received).toHaveLength(1)
        })

        it('does not resend after a response timeout', async () => {
            script = [{ delayMs: 500 }]
            expect(await client({ timeoutMs: 50 }).capture(baseEvent)).toBe('failed')
            expect(received).toHaveLength(1)
        })
    })

    describe('logs', () => {
        it('logs no quota drop and one line per other reason', async () => {
            const warn = jest.spyOn(logger, 'warn')
            script = [
                { status: 402 },
                { result: 'drop', details: 'events_over_quota' },
                { result: 'drop', details: 'invalid_options' },
                { result: 'drop', details: 'invalid_options' },
            ]
            const sender = client()
            for (let i = 0; i < 4; i++) {
                await sender.capture(baseEvent)
            }

            expect(warn).toHaveBeenCalledTimes(1)
            expect(warn).toHaveBeenCalledWith('CDP capture v1 event not stored', {
                reason: 'drop:invalid_options',
                suppressed: 0,
                team_id: 1,
                lane: 'analytics',
                request_id: expect.any(String),
                details: 'invalid_options',
            })
        })
    })

    it('counts a details value it does not know as other', async () => {
        const before = await eventsMetric({ lane: 'analytics', result: 'drop', details: 'other' })
        script = [{ result: 'drop', details: 'a_new_reason' }]
        await client().capture(baseEvent)
        expect(await eventsMetric({ lane: 'analytics', result: 'drop', details: 'other' })).toBe(before + 1)
    })
})

describe('toV1Event', () => {
    const build = (overrides: Partial<InternalCaptureEvent>): ReturnType<typeof toV1Event> =>
        toV1Event({ ...baseEvent, ...overrides }, 'uuid-1', '2026-02-02T00:00:00.000Z')

    it('moves legacy option properties into options', () => {
        const built = build({
            properties: {
                $process_person_profile: false,
                $cookieless_mode: true,
                $product_tour_id: 'tour',
                $ignore_sent_at: false,
                $ip: '203.0.113.7',
                kept: 1,
            },
        })
        expect(built).toEqual({
            event: expect.objectContaining({
                properties: { $ip: '203.0.113.7', kept: 1, capture_internal: true },
                options: {
                    disable_skew_correction: true,
                    process_person_profile: false,
                    cookieless_mode: true,
                    product_tour_id: 'tour',
                },
            }),
        })
    })

    it.each([
        [
            'capture_internal and $lib',
            { capture_internal: false, $lib: 'custom' },
            { $lib: 'custom', $geoip_disable: true },
        ],
        ['a $geoip_disable opt-out', { $geoip_disable: false }, { $geoip_disable: false }],
    ])('overwrites capture_internal and keeps caller-set %s', (_name, properties, expected) => {
        const built = build({ properties })
        expect('event' in built && built.event.properties).toEqual({ ...expected, capture_internal: true })
    })

    const lifted = (id: unknown): Record<string, unknown> => ({ session_id: id, window_id: id })
    const leftInProperties = (id: unknown): Record<string, unknown> => ({ $session_id: id, $window_id: id })

    it.each([
        ['a string', 'id-1', lifted('id-1')],
        ['a number', 42, leftInProperties(42)],
        ['an object', { id: 1 }, leftInProperties({ id: 1 })],
        ['a lone surrogate', '\ud800', leftInProperties('\ud800')],
    ])('lifts $session_id and $window_id only as well-formed strings: %s', (_name, id, expected) => {
        const built = build({ properties: { $session_id: id, $window_id: id } })
        const event = 'event' in built ? built.event : undefined
        expect({
            session_id: event?.session_id,
            window_id: event?.window_id,
            $session_id: event?.properties.$session_id,
            $window_id: event?.properties.$window_id,
        }).toEqual({
            session_id: undefined,
            window_id: undefined,
            $session_id: undefined,
            $window_id: undefined,
            ...expected,
        })
    })

    it.each([
        ['a number', 23, '23'],
        ['an array', ['a', 'b'], '["a","b"]'],
        [
            'an object, with keys sorted at every level',
            { b: 1, a: { d: [{ z: 1, y: 2 }], c: 1 } },
            '{"a":{"c":1,"d":[{"y":2,"z":1}]},"b":1}',
        ],
        ['padding', '  user-1  ', 'user-1'],
        ['a NUL', 'a\0b', 'a\uFFFDb'],
        ['200 ASCII bytes', 'x'.repeat(200), 'x'.repeat(200)],
        ['a multibyte id over 200 bytes', 'é'.repeat(150), 'é'.repeat(100)],
    ])('normalizes a distinct_id like legacy capture: %s', (_name, distinctId, expected) => {
        expect(build({ distinct_id: distinctId as any })).toEqual({
            event: expect.objectContaining({ distinct_id: expected }),
        })
    })

    it.each([
        ['an empty distinct_id', { distinct_id: '   ' }, 'missing_distinct_id'],
        ['a null distinct_id', { distinct_id: null as any }, 'missing_distinct_id'],
        ['an empty event name', { event: '' }, 'missing_event_name'],
        ['a lone surrogate in distinct_id', { distinct_id: 'a\udc00' }, 'invalid_unicode'],
        ['a lone surrogate in the event name', { event: 'e\ud800' }, 'invalid_unicode'],
    ])('refuses %s', (_name, overrides, invalid) => {
        expect(build(overrides)).toEqual({ invalid })
    })

    it('uses the send time when the event has no timestamp', () => {
        expect(build({ timestamp: undefined })).toEqual({
            event: expect.objectContaining({ timestamp: '2026-02-02T00:00:00.000Z' }),
        })
    })
})

describe('LogGate', () => {
    it('admits one line per key per interval and reports what it held back', () => {
        let now = 0
        const gate = new LogGate(10_000, () => now)

        expect(gate.admit('a')).toBe(0)
        expect(gate.admit('a')).toBeNull()
        expect(gate.admit('b')).toBe(0)
        now = 9_999
        expect(gate.admit('a')).toBeNull()
        now = 10_000
        expect(gate.admit('a')).toBe(2)
    })
})
