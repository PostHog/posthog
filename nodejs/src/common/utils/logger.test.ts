import { TraceFlags, trace } from '@opentelemetry/api'
import pino from 'pino'
import { Writable } from 'stream'

import { parseJSON } from './json-parse'
import { KAFKA_LOG_REDACTION, Logger } from './logger'

describe('Logger', () => {
    const loggerAtLevel = (level: string): { Logger: typeof Logger; trace: typeof trace } => {
        const previous = process.env.LOG_LEVEL
        process.env.LOG_LEVEL = level
        try {
            let loaded = { Logger, trace }
            jest.isolateModules(() => {
                loaded = {
                    Logger: jest.requireActual<typeof import('./logger')>('./logger').Logger,
                    trace: jest.requireActual<typeof import('@opentelemetry/api')>('@opentelemetry/api').trace,
                }
            })
            return loaded
        } finally {
            if (previous === undefined) {
                delete process.env.LOG_LEVEL
            } else {
                process.env.LOG_LEVEL = previous
            }
        }
    }

    const atDebug = loggerAtLevel('debug')

    const captureLogger = (
        LoggerClass: typeof Logger = Logger
    ): { logger: Logger; records: () => Record<string, unknown>[] } => {
        let output = ''
        const destination = new Writable({
            write(chunk, _encoding, callback) {
                output += chunk.toString()
                callback()
            },
        })
        return {
            logger: new LoggerClass('test', destination),
            records: () =>
                output
                    .split('\n')
                    .filter(Boolean)
                    .map((line) => parseJSON(line)),
        }
    }

    it.each([
        ['a message', ['test'], { msg: '[TEST] test' }],
        [
            'multiple values',
            ['test', 2, new Error('error'), { extra: 'extra' }],
            { msg: '[TEST] test 2 Error: error', extra: 'extra' },
        ],
        ['an error value', [new Error('error')], { msg: '[TEST] Error: error' }],
        ['an array value', ['test', Object.assign(['first'], { status: 503 })], { 0: 'first', status: 503 }],
    ])('should log %s', (_name, args, expected) => {
        const { logger, records } = captureLogger(atDebug.Logger)
        logger.info(...args)
        expect(records()).toEqual([expect.objectContaining(expected)])
    })

    const readOnceSerializer = <T extends { state: string }>(value: T): T => {
        let reads = 0
        return Object.defineProperty(value, 'toJSON', {
            get: () => (reads++ === 0 ? () => ({ state: value.state }) : undefined),
        })
    }

    const withThrowingToJSON = <T extends object>(value: T): T =>
        Object.defineProperty(value, 'toJSON', {
            get(): never {
                throw new Error('toJSON failed')
            },
        })

    it('scrubs credentials from the message and the extra values', () => {
        const { logger, records } = captureLogger()
        const loop: Record<string, unknown> = { url: 'https://example.com/h?token=abc' }
        class RequestError extends Error {}
        Object.defineProperty(RequestError.prototype, 'endpoint', {
            value: 'https://u:fake-pw@example.com',
            enumerable: true,
        })
        loop.self = loop
        loop.again = loop
        class Request {
            url = 'https://u:fake-pw@example.com/a?token=fake'
        }
        logger.error(
            'fetch failed for https://user:pw@example.com/a?token=abc',
            withThrowingToJSON({
                err: Object.assign(
                    new RequestError('boom https://u:fake-pw@example.com', {
                        cause: new Error('inner https://u:fake-pw@example.com'),
                    }),
                    { config: { headers: { authorization: 'Bearer fake0token0value0x1' } } }
                ),
                loop,
                request: new Request(),
                url: 'https://example.com/b?api_key=abc&page=2',
                headers: ['Bearer fake.jwt-token-0123456789'],
                target: new URL('https://user:pw@example.com/c?token=abc#setup'),
                origin: Object.assign(new URL('https://user:pw@example.com/private?token=abc'), {
                    toJSON: () => 'https://example.com',
                }),
                list: Object.defineProperty(['https://example.com/d?token=abc'], 'map', {
                    value: 1,
                    enumerable: true,
                }),
                bare: Object.assign(Object.create(null), { location: 'https://example.com/e?token=abc' }),
                detail: { toJSON: null, url: 'https://example.com/f?token=abc' },
                status: Object.defineProperty({ state: 'failed', source: 'https://u:pw@example.com' }, 'toJSON', {
                    value: () => ({ state: 'failed' }),
                }),
                report: readOnceSerializer({ state: 'failed', source: 'https://u:pw@example.com' }),
                self: {
                    url: 'https://example.com/g?token=abc',
                    toJSON(): unknown {
                        return this
                    },
                },
                filtered: Object.assign(['https://example.com/i?token=abc'], {
                    *[Symbol.iterator]() {},
                }),
                note: { message: 'saved', constructor: 'https://u:fake-pw@example.com' },
                key: `sk-${'a'.repeat(9_000_000)}`,
                keyed: { toJSON: (key: string) => (key === '' ? 'top level' : `nested under ${key}`) },
            })
        )
        const logged = records()
        expect(JSON.stringify(logged)).not.toMatch(/fake-pw|fake0token0value0x1|user:pw|=abc/)
        expect(logged).toEqual([
            expect.objectContaining({
                msg: '[TEST] fetch failed for https://example.com/a?token=[REDACTED]',
                err: expect.objectContaining({
                    type: 'RequestError',
                    message: 'boom https://example.com: inner https://example.com',
                    stack: expect.stringMatching(
                        /^Error: boom https:\/\/example\.com\n[^]*\ncaused by: Error: inner https:\/\/example\.com\n/
                    ),
                    config: { headers: { authorization: '[REDACTED]' } },
                }),
                loop: { url: 'https://example.com/h?token=[REDACTED]', self: '[Circular]', again: '[Circular]' },
                request: { url: 'https://example.com/a?token=[REDACTED]' },
                url: 'https://example.com/b?api_key=[REDACTED]&page=2',
                headers: ['Bearer [REDACTED]'],
                target: 'https://example.com/c?token=[REDACTED]#setup',
                origin: 'https://example.com',
                list: ['https://example.com/d?token=[REDACTED]'],
                bare: { location: 'https://example.com/e?token=[REDACTED]' },
                detail: { toJSON: null, url: 'https://example.com/f?token=[REDACTED]' },
                status: { state: 'failed' },
                report: { state: 'failed' },
                self: { url: 'https://example.com/g?token=[REDACTED]' },
                filtered: ['https://example.com/i?token=[REDACTED]'],
                note: { message: 'saved', constructor: 'https://example.com' },
                key: '[REDACTED]',
                keyed: 'top level',
            }),
        ])
    })

    const withThrowingGetter = <T extends object>(value: T): T =>
        Object.defineProperty(value, 'broken', {
            enumerable: true,
            get(): string {
                throw new Error('getter failed')
            },
        })

    const throwingProxy = new Proxy(() => undefined, {
        getPrototypeOf(): object {
            throw new Error('trap failed')
        },
    })

    it.each([
        ['a disabled level', 0, (logger: Logger) => logger.debug('lookup failed', withThrowingGetter({}))],
        [
            'a nested object',
            1,
            (logger: Logger) => logger.error('lookup failed', { detail: { payload: withThrowingGetter({}) } }),
        ],
        ['a proxied function', 1, (logger: Logger) => logger.error('lookup failed', { handler: throwingProxy })],
    ])('logs without throwing when a getter throws for %s', (_name, emitted, log) => {
        const { logger, records } = captureLogger(loggerAtLevel('info').Logger)
        expect(() => log(logger)).not.toThrow()
        expect(records()).toHaveLength(emitted)
    })

    it('should nicely serialise error values', () => {
        const { logger, records } = captureLogger(atDebug.Logger)
        logger.info('Errored!!!', {
            err: new AggregateError([new TypeError('first failure')], 'all failed'),
            error: new Error('nested error'),
        })
        logger.info('Timed out', { err: new DOMException('timeout https://u:fake-pw@example.com', 'TimeoutError') })
        class StatusError extends Error {
            toJSON(): unknown {
                return { status: 503 }
            }
        }
        logger.info('Unavailable', { err: new StatusError('upstream down') })
        logger.info('Rejected', {
            err: Object.assign(new Error('rejected'), { diagnostic: 'internal', toJSON: () => ({ status: 401 }) }),
        })
        expect(records()).toEqual([
            expect.objectContaining({
                err: expect.objectContaining({
                    type: 'AggregateError',
                    message: 'all failed',
                    aggregateErrors: [expect.objectContaining({ type: 'TypeError', message: 'first failure' })],
                }),
                error: {},
                msg: '[TEST] Errored!!!',
            }),
            expect.objectContaining({
                err: expect.objectContaining({ type: 'DOMException', message: 'timeout https://example.com' }),
            }),
            expect.objectContaining({
                err: expect.objectContaining({ type: 'StatusError', message: 'upstream down' }),
            }),
            expect.objectContaining({ err: { status: 401 } }),
        ])
    })

    it('should add the active trace context', () => {
        const getActiveSpan = jest.spyOn(atDebug.trace, 'getActiveSpan').mockReturnValue(
            trace.wrapSpanContext({
                traceId: '0af7651916cd43dd8448eb211c80319c',
                spanId: 'b7ad6b7169203331',
                traceFlags: TraceFlags.SAMPLED,
            })
        )
        const { logger, records } = captureLogger(atDebug.Logger)
        try {
            logger.info('test', { extra: 'extra' })
        } finally {
            getActiveSpan.mockRestore()
        }
        expect(records()).toEqual([
            expect.objectContaining({
                extra: 'extra',
                msg: '[TEST] test',
                span_id: 'b7ad6b7169203331',
                trace_id: '0af7651916cd43dd8448eb211c80319c',
            }),
        ])
    })

    it.each([
        ['at the top level', { 'sasl.password': 'hunter2', 'sasl.mechanisms': 'PLAIN' }],
        ['one level down', { config: { 'sasl.username': 'hunter2', 'sasl.mechanisms': 'PLAIN' } }],
    ])('redacts a kafka credential logged %s', (_, extra) => {
        let output = ''
        const destination = new Writable({
            write(chunk, _encoding, callback) {
                output += chunk.toString()
                callback()
            },
        })

        pino({ redact: KAFKA_LOG_REDACTION }, destination).info(extra)

        expect(output).not.toContain('hunter2')
        expect(output).toContain('"***"')
        expect(output).toContain('"PLAIN"')
    })

    // Entrypoints without plugin-server database env (e.g. the recording rasterizer)
    // import this module transitively. Guards against reintroducing a defaultConfig
    // import, which throws at module load when that env is missing. NODE_ENV must be
    // production here: in the test env, config falls back to a default DATABASE_URL,
    // so the throw this test guards against would never fire.
    it('loads without plugin-server database env', async () => {
        const saved: Record<string, string | undefined> = {
            NODE_ENV: process.env.NODE_ENV,
            DEBUG: process.env.DEBUG,
            DATABASE_URL: process.env.DATABASE_URL,
            POSTHOG_DB_NAME: process.env.POSTHOG_DB_NAME,
        }
        process.env.NODE_ENV = 'production'
        delete process.env.DEBUG
        delete process.env.DATABASE_URL
        delete process.env.POSTHOG_DB_NAME
        let isolated: typeof import('./logger') | undefined
        try {
            jest.isolateModules(() => {
                isolated = require('./logger')
            })
        } finally {
            for (const [key, value] of Object.entries(saved)) {
                if (value === undefined) {
                    delete process.env[key]
                } else {
                    process.env[key] = value
                }
            }
        }
        expect(isolated!.logger).toBeInstanceOf(isolated!.Logger)
        await isolated!.shutdownLogger()
    })
})
