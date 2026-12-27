import { diag, DiagConsoleLogger, DiagLogLevel, SpanKind, SpanStatusCode } from '@opentelemetry/api'
import {
    InMemorySpanExporter,
    type ReadableSpan,
    SimpleSpanProcessor,
    type SpanProcessor,
} from '@opentelemetry/sdk-trace-node'
import { Hono } from 'hono'
import { createServer, type IncomingHttpHeaders, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import { initTracing, startTracing, type Tracing, tracingConfigFromEnv, tracingMiddleware } from '@/hono/tracing'

const UPSTREAM_TRACE_ID = '0af7651916cd43dd8448eb211c80319c'
const UPSTREAM_SPAN_ID = 'b7ad6b7169203331'
const SAMPLED_TRACEPARENT = `00-${UPSTREAM_TRACE_ID}-${UPSTREAM_SPAN_ID}-01`
const UNSAMPLED_TRACEPARENT = `00-${UPSTREAM_TRACE_ID}-${UPSTREAM_SPAN_ID}-00`

describe('tracingConfigFromEnv', () => {
    const ENDPOINT = 'http://collector.example.com:4317'
    const DEFAULTS = {
        endpoint: ENDPOINT,
        serviceName: 'posthog-mcp',
        apiOrigins: ['https://us.posthog.com', 'https://eu.posthog.com'],
    }

    it.each([
        ['no endpoint', {}, null],
        ['empty endpoint', { OTEL_EXPORTER_OTLP_ENDPOINT: '' }, null],
        ['SDK disabled', { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_SDK_DISABLED: 'true' }, null],
        ['SDK disabled in capitals', { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_SDK_DISABLED: 'TRUE' }, null],
        ['endpoint only', { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT }, { ...DEFAULTS, sampleRatio: 0 }],
        ['traces endpoint only', { OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: ENDPOINT }, { ...DEFAULTS, sampleRatio: 0 }],
        [
            'traces endpoint over the general one',
            {
                OTEL_EXPORTER_OTLP_ENDPOINT: 'http://general.example.com:4317',
                OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: ENDPOINT,
            },
            { ...DEFAULTS, sampleRatio: 0 },
        ],
        [
            'SDK explicitly enabled',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_SDK_DISABLED: 'false' },
            { ...DEFAULTS, sampleRatio: 0 },
        ],
        [
            'service name and ratio',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_SERVICE_NAME: 'mcp-eu', OTEL_TRACES_SAMPLER_ARG: '0.25' },
            { ...DEFAULTS, serviceName: 'mcp-eu', sampleRatio: 0.25 },
        ],
        [
            'unparseable ratio',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_TRACES_SAMPLER_ARG: 'lots' },
            { ...DEFAULTS, sampleRatio: 0 },
        ],
        [
            'ratio above one',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_TRACES_SAMPLER_ARG: '7' },
            { ...DEFAULTS, sampleRatio: 1 },
        ],
        [
            'negative ratio',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_TRACES_SAMPLER_ARG: '-1' },
            { ...DEFAULTS, sampleRatio: 0 },
        ],
    ])('%s', (_name, env, expected) => {
        expect(tracingConfigFromEnv(env)).toEqual(expected)
    })
})

describe('initTracing', () => {
    afterEach(() => {
        vi.restoreAllMocks()
    })

    it('does not log credentials embedded in the collector endpoint', async () => {
        const info = vi.spyOn(console, 'info').mockImplementation(() => undefined)

        const tracing = initTracing({ OTEL_EXPORTER_OTLP_ENDPOINT: 'http://user:url-secret@127.0.0.1:4317' })
        await tracing?.shutdown()

        expect(info).toHaveBeenCalledTimes(1)
        expect(String(info.mock.calls[0])).not.toContain('url-secret')
    })

    it('starts without tracing, and without logging credentials, when the collector URL does not parse', () => {
        vi.spyOn(console, 'info').mockImplementation(() => undefined)
        const error = vi.spyOn(console, 'error').mockImplementation(() => undefined)

        const tracing = initTracing({ OTEL_EXPORTER_OTLP_ENDPOINT: 'http://user:url-secret@127.0.0.1:not-a-port' })

        expect(tracing).toBeNull()
        expect(error).toHaveBeenCalledTimes(1)
        expect(JSON.stringify(error.mock.calls)).not.toContain('url-secret')
    })

    it('registers a diagnostic logger before the exporter starts', async () => {
        vi.spyOn(console, 'info').mockImplementation(() => undefined)
        const setLogger = vi.spyOn(diag, 'setLogger')

        const tracing = initTracing({ OTEL_EXPORTER_OTLP_ENDPOINT: 'http://127.0.0.1:4317' })
        await tracing?.shutdown()

        expect(setLogger).toHaveBeenCalledWith(expect.any(DiagConsoleLogger), DiagLogLevel.WARN)
    })
})

describe('request tracing', () => {
    let exporter: InMemorySpanExporter
    const downstreamHeaders: IncomingHttpHeaders[] = []
    let tracing: Tracing
    let downstream: Server
    let downstreamUrl: string
    let unreachableOrigin: string

    const app = new Hono()
    app.use('*', tracingMiddleware)
    app.get('/mcp', async (c) => {
        await fetch(`${downstreamUrl}api/projects?token=query-secret`, {
            headers: { 'User-Agent': 'posthog/caller-agent-id' },
        })
        return c.text('ok')
    })
    app.get('/mcp/unreachable', async (c) => {
        await fetch(`${unreachableOrigin}/customer-endpoint-name`).catch(() => undefined)
        return c.text('ok')
    })
    app.get('/mcp/status/:code', (c) => c.body(null, Number(c.req.param('code')) as 200))
    app.get('/mcp/throws', () => {
        throw new Error('handler failed with error-secret')
    })
    app.get('/health', (c) => c.text('ok'))
    app.get('/healthz', (c) => c.text('ok'))
    app.get('/readyz', (c) => c.text('ok'))
    app.get('/metrics', (c) => c.text('ok'))

    const traceAt = (sampleRatio: number, apiOrigins = [new URL(downstreamUrl).origin, unreachableOrigin]): void => {
        exporter = new InMemorySpanExporter()
        tracing = startTracing(
            { endpoint: 'unused', serviceName: 'mcp-test', sampleRatio, apiOrigins },
            new SimpleSpanProcessor(exporter)
        )
    }

    beforeAll(async () => {
        downstream = createServer((req, res) => {
            downstreamHeaders.push(req.headers)
            res.end('ok')
        })
        await new Promise<void>((resolve) => downstream.listen(0, '127.0.0.1', resolve))
        downstreamUrl = `http://127.0.0.1:${(downstream.address() as AddressInfo).port}/`

        const closed = createServer()
        await new Promise<void>((resolve) => closed.listen(0, '127.0.0.1', resolve))
        unreachableOrigin = `http://127.0.0.1:${(closed.address() as AddressInfo).port}`
        await new Promise((resolve) => closed.close(resolve))
    })

    afterEach(async () => {
        await tracing.shutdown()
        downstreamHeaders.length = 0
    })

    afterAll(async () => {
        await new Promise((resolve) => downstream.close(resolve))
    })

    const requestSpan = (): ReadableSpan => {
        const spans = exporter.getFinishedSpans().filter((span) => span.kind === SpanKind.SERVER)
        expect(spans).toHaveLength(1)
        return spans[0]!
    }

    it('continues the caller trace and passes only traceparent on to outbound requests', async () => {
        traceAt(1)

        const response = await app.request('/mcp', {
            headers: { traceparent: SAMPLED_TRACEPARENT, tracestate: 'vendor=state', baggage: 'key=baggage-value' },
        })

        expect(response.status).toBe(200)
        const span = requestSpan()
        expect(span.name).toBe('GET /mcp')
        expect(span.spanContext().traceId).toBe(UPSTREAM_TRACE_ID)
        expect(span.parentSpanContext?.spanId).toBe(UPSTREAM_SPAN_ID)
        expect(span.attributes).toMatchObject({
            'http.request.method': 'GET',
            'http.route': '/mcp',
            'http.response.status_code': 200,
        })

        expect(downstreamHeaders).toHaveLength(1)
        expect(downstreamHeaders[0]).not.toHaveProperty('baggage')
        expect(downstreamHeaders[0]).not.toHaveProperty('tracestate')
        const [, traceId, parentSpanId, flags] = (downstreamHeaders[0]!.traceparent as string).split('-')
        expect(traceId).toBe(UPSTREAM_TRACE_ID)
        expect(parentSpanId).not.toBe(UPSTREAM_SPAN_ID)
        expect(flags).toBe('01')
    })

    it('exports no path, query string, user agent, or error text', async () => {
        traceAt(1)

        await app.request('/mcp')
        await app.request('/mcp/throws')
        await app.request('/mcp/unreachable')

        const exported = JSON.stringify(
            exporter.getFinishedSpans().map((span) => [span.attributes, span.events, span.status])
        )
        expect(exported).toContain(new URL(downstreamUrl).origin)
        expect(exported).not.toContain('api/projects')
        expect(exported).not.toContain('customer-endpoint-name')
        expect(exported).not.toContain('query-secret')
        expect(exported).not.toContain('error-secret')
        expect(exported).not.toContain('fetch failed')
        expect(exported).not.toContain('caller-agent-id')
        const failedCall = exporter.getFinishedSpans().find((span) => span.kind === SpanKind.CLIENT && span.status.code)
        expect(failedCall?.status).toEqual({ code: SpanStatusCode.ERROR })
    })

    it('keeps a caller with a chosen trace id within the sample ratio', async () => {
        traceAt(0.001)
        // The lowest trace id passes every sampler that decides from the trace id.
        const traceparent = `00-${'0'.repeat(31)}1-${UPSTREAM_SPAN_ID}-01`

        for (let i = 0; i < 200; i++) {
            await app.request('/mcp/status/200', { headers: { traceparent } })
        }

        expect(exporter.getFinishedSpans().length).toBeLessThan(20)
    })

    it('stops waiting for a collector that does not answer the final flush', async () => {
        vi.useFakeTimers()
        try {
            const unansweredFlush: SpanProcessor = {
                onStart: () => undefined,
                onEnd: () => undefined,
                forceFlush: () => new Promise(() => undefined),
                shutdown: () => new Promise(() => undefined),
            }
            const stuck = startTracing(
                { endpoint: 'unused', serviceName: 'mcp-test', sampleRatio: 1, apiOrigins: [] },
                unansweredFlush
            )
            let finished = false
            const shutdown = stuck.shutdown().then(() => {
                finished = true
            })

            await vi.advanceTimersByTimeAsync(4999)
            expect(finished).toBe(false)
            await vi.advanceTimersByTimeAsync(1)
            await shutdown
            expect(finished).toBe(true)
        } finally {
            vi.useRealTimers()
            traceAt(0)
        }
    })

    it.each([
        ['no caller trace at a sample ratio of 1', 1, {}, 1],
        ['no caller trace at a sample ratio of 0', 0, {}, 0],
        ['an unsampled caller at a sample ratio of 1', 1, { traceparent: UNSAMPLED_TRACEPARENT }, 1],
        ['a sampled caller at a sample ratio of 0', 0, { traceparent: SAMPLED_TRACEPARENT }, 0],
    ])('%s exports the expected number of request spans', async (_name, sampleRatio, headers, expectedSpans) => {
        traceAt(sampleRatio)

        const response = await app.request('/mcp/status/200', { headers })

        expect(response.status).toBe(200)
        expect(exporter.getFinishedSpans()).toHaveLength(expectedSpans)
    })

    it.each([
        [200, SpanStatusCode.UNSET],
        [404, SpanStatusCode.UNSET],
        [500, SpanStatusCode.ERROR],
        [503, SpanStatusCode.ERROR],
    ])('records a %i response with span status %i', async (status, expectedStatus) => {
        traceAt(1)

        await app.request(`/mcp/status/${status}`)

        const span = requestSpan()
        expect(span.attributes['http.response.status_code']).toBe(status)
        expect(span.status.code).toBe(expectedStatus)
    })

    it('ends the span as an error when the handler throws', async () => {
        traceAt(1)

        const response = await app.request('/mcp/throws')

        expect(response.status).toBe(500)
        const span = requestSpan()
        expect(span.status.code).toBe(SpanStatusCode.ERROR)
    })

    it('sends no trace header to an origin that is not the PostHog API', async () => {
        traceAt(1, ['https://us.posthog.com'])

        await app.request('/mcp')

        expect(downstreamHeaders.map((headers) => headers.traceparent)).toEqual([undefined])
        expect(exporter.getFinishedSpans().map((span) => span.kind)).toEqual([SpanKind.SERVER])
    })

    it('sends no trace header for a request this service did not sample', async () => {
        traceAt(0)

        await app.request('/mcp', { headers: { traceparent: SAMPLED_TRACEPARENT } })

        expect(downstreamHeaders.map((headers) => headers.traceparent)).toEqual([undefined])
    })

    it('starts no trace for an outbound request made outside an inbound request', async () => {
        traceAt(1)

        await fetch(downstreamUrl)

        expect(exporter.getFinishedSpans()).toHaveLength(0)
        expect(downstreamHeaders.map((headers) => headers.traceparent)).toEqual([undefined])
    })

    it.each(['/health', '/healthz', '/readyz', '/metrics'])('does not trace %s', async (path) => {
        traceAt(1)

        const response = await app.request(path)

        expect(response.status).toBe(200)
        expect(exporter.getFinishedSpans()).toHaveLength(0)
    })
})
