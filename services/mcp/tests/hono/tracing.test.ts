import { SpanKind, SpanStatusCode } from '@opentelemetry/api'
import { InMemorySpanExporter, type ReadableSpan, SimpleSpanProcessor } from '@opentelemetry/sdk-trace-node'
import { Hono } from 'hono'
import { createServer, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'

import { startTracing, type Tracing, tracingConfigFromEnv, tracingMiddleware } from '@/hono/tracing'

const UPSTREAM_TRACE_ID = '0af7651916cd43dd8448eb211c80319c'
const UPSTREAM_SPAN_ID = 'b7ad6b7169203331'
const SAMPLED_TRACEPARENT = `00-${UPSTREAM_TRACE_ID}-${UPSTREAM_SPAN_ID}-01`
const UNSAMPLED_TRACEPARENT = `00-${UPSTREAM_TRACE_ID}-${UPSTREAM_SPAN_ID}-00`

describe('tracingConfigFromEnv', () => {
    const ENDPOINT = 'http://collector.example.com:4317'

    it.each([
        ['no endpoint', {}, null],
        ['empty endpoint', { OTEL_EXPORTER_OTLP_ENDPOINT: '' }, null],
        ['SDK disabled', { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_SDK_DISABLED: 'true' }, null],
        [
            'endpoint only',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT },
            { endpoint: ENDPOINT, serviceName: 'posthog-mcp', sampleRatio: 0 },
        ],
        [
            'SDK explicitly enabled',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_SDK_DISABLED: 'false' },
            { endpoint: ENDPOINT, serviceName: 'posthog-mcp', sampleRatio: 0 },
        ],
        [
            'service name and ratio',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_SERVICE_NAME: 'mcp-eu', OTEL_TRACES_SAMPLER_ARG: '0.25' },
            { endpoint: ENDPOINT, serviceName: 'mcp-eu', sampleRatio: 0.25 },
        ],
        [
            'unparseable ratio',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_TRACES_SAMPLER_ARG: 'lots' },
            { endpoint: ENDPOINT, serviceName: 'posthog-mcp', sampleRatio: 0 },
        ],
        [
            'ratio above one',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_TRACES_SAMPLER_ARG: '7' },
            { endpoint: ENDPOINT, serviceName: 'posthog-mcp', sampleRatio: 1 },
        ],
        [
            'negative ratio',
            { OTEL_EXPORTER_OTLP_ENDPOINT: ENDPOINT, OTEL_TRACES_SAMPLER_ARG: '-1' },
            { endpoint: ENDPOINT, serviceName: 'posthog-mcp', sampleRatio: 0 },
        ],
    ])('%s', (_name, env, expected) => {
        expect(tracingConfigFromEnv(env)).toEqual(expected)
    })
})

describe('request tracing', () => {
    let exporter: InMemorySpanExporter
    const downstreamTraceparents: (string | undefined)[] = []
    let tracing: Tracing
    let downstream: Server
    let downstreamUrl: string

    const app = new Hono()
    app.use('*', tracingMiddleware)
    app.get('/mcp', async (c) => {
        await fetch(downstreamUrl)
        return c.text('ok')
    })
    app.get('/mcp/status/:code', (c) => c.body(null, Number(c.req.param('code')) as 200))
    app.get('/mcp/throws', () => {
        throw new Error('handler failed')
    })
    app.get('/health', (c) => c.text('ok'))
    app.get('/healthz', (c) => c.text('ok'))
    app.get('/readyz', (c) => c.text('ok'))
    app.get('/metrics', (c) => c.text('ok'))

    const traceAt = (sampleRatio: number): void => {
        exporter = new InMemorySpanExporter()
        tracing = startTracing(
            { endpoint: 'unused', serviceName: 'mcp-test', sampleRatio },
            new SimpleSpanProcessor(exporter)
        )
    }

    beforeAll(async () => {
        downstream = createServer((req, res) => {
            downstreamTraceparents.push(req.headers.traceparent as string | undefined)
            res.end('ok')
        })
        await new Promise<void>((resolve) => downstream.listen(0, '127.0.0.1', resolve))
        downstreamUrl = `http://127.0.0.1:${(downstream.address() as AddressInfo).port}/`
    })

    afterEach(async () => {
        await tracing.shutdown()
        downstreamTraceparents.length = 0
    })

    afterAll(async () => {
        await new Promise((resolve) => downstream.close(resolve))
    })

    const requestSpan = (): ReadableSpan => {
        const spans = exporter.getFinishedSpans().filter((span) => span.kind === SpanKind.SERVER)
        expect(spans).toHaveLength(1)
        return spans[0]!
    }

    it('continues the caller trace and passes it on to outbound requests', async () => {
        traceAt(1)

        const response = await app.request('/mcp', { headers: { traceparent: SAMPLED_TRACEPARENT } })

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

        expect(downstreamTraceparents).toHaveLength(1)
        const [, traceId, parentSpanId, flags] = downstreamTraceparents[0]!.split('-')
        expect(traceId).toBe(UPSTREAM_TRACE_ID)
        expect(parentSpanId).not.toBe(UPSTREAM_SPAN_ID)
        expect(flags).toBe('01')
    })

    it.each([
        ['no caller trace at a sample ratio of 1', 1, {}, 1],
        ['no caller trace at a sample ratio of 0', 0, {}, 0],
        ['an unsampled caller at a sample ratio of 1', 1, { traceparent: UNSAMPLED_TRACEPARENT }, 0],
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

    it('starts no trace for an outbound request made outside an inbound request', async () => {
        traceAt(1)

        await fetch(downstreamUrl)

        expect(exporter.getFinishedSpans()).toHaveLength(0)
        expect(downstreamTraceparents).toEqual([undefined])
    })

    it.each(['/health', '/healthz', '/readyz', '/metrics'])('does not trace %s', async (path) => {
        traceAt(1)

        const response = await app.request(path)

        expect(response.status).toBe(200)
        expect(exporter.getFinishedSpans()).toHaveLength(0)
    })
})
