import { context, propagation, SpanKind, SpanStatusCode, trace } from '@opentelemetry/api'
import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-grpc'
import { registerInstrumentations } from '@opentelemetry/instrumentation'
import { UndiciInstrumentation } from '@opentelemetry/instrumentation-undici'
import { resourceFromAttributes } from '@opentelemetry/resources'
import {
    BatchSpanProcessor,
    NodeTracerProvider,
    ParentBasedSampler,
    type SpanProcessor,
    TraceIdRatioBasedSampler,
} from '@opentelemetry/sdk-trace-node'
import {
    ATTR_HTTP_REQUEST_METHOD,
    ATTR_HTTP_RESPONSE_STATUS_CODE,
    ATTR_HTTP_ROUTE,
    ATTR_SERVICE_NAME,
} from '@opentelemetry/semantic-conventions'
import { type MiddlewareHandler } from 'hono'

import { routeLabel } from './metrics'

export type TracingConfig = {
    endpoint: string
    serviceName: string
    sampleRatio: number
}

export type Tracing = {
    shutdown: () => Promise<void>
}

const DEFAULT_SERVICE_NAME = 'posthog-mcp'
const UNTRACED_PATHS = new Set(['/health', '/healthz', '/readyz', '/metrics'])

function parseSampleRatio(value: string | undefined): number {
    const ratio = Number(value)
    return Number.isFinite(ratio) ? Math.min(Math.max(ratio, 0), 1) : 0
}

export function tracingConfigFromEnv(env: Record<string, string | undefined>): TracingConfig | null {
    const endpoint = env.OTEL_EXPORTER_OTLP_ENDPOINT
    if (!endpoint || env.OTEL_SDK_DISABLED === 'true') {
        return null
    }
    return {
        endpoint,
        serviceName: env.OTEL_SERVICE_NAME || DEFAULT_SERVICE_NAME,
        sampleRatio: parseSampleRatio(env.OTEL_TRACES_SAMPLER_ARG),
    }
}

// Any client on the internet can send `traceparent` with the sampled flag set. The ratio applies to
// those requests too, so that callers cannot raise the span volume above the configured share.
function requestSampler(sampleRatio: number): ParentBasedSampler {
    const ratioSampler = new TraceIdRatioBasedSampler(sampleRatio)
    return new ParentBasedSampler({ root: ratioSampler, remoteParentSampled: ratioSampler })
}

export function startTracing(
    config: TracingConfig,
    spanProcessor: SpanProcessor = new BatchSpanProcessor(new OTLPTraceExporter({ url: config.endpoint }))
): Tracing {
    const provider = new NodeTracerProvider({
        resource: resourceFromAttributes({ [ATTR_SERVICE_NAME]: config.serviceName }),
        sampler: requestSampler(config.sampleRatio),
        spanProcessors: [spanProcessor],
    })
    provider.register()
    const unregisterInstrumentations = registerInstrumentations({
        tracerProvider: provider,
        instrumentations: [new UndiciInstrumentation({ requireParentforSpans: true })],
    })
    return {
        shutdown: async () => {
            unregisterInstrumentations()
            await provider.shutdown()
            trace.disable()
            context.disable()
            propagation.disable()
        },
    }
}

export function initTracing(env: Record<string, string | undefined> = process.env): Tracing | null {
    const config = tracingConfigFromEnv(env)
    if (!config) {
        return null
    }
    console.info(`[MCP] Tracing to ${config.endpoint} at a sample ratio of ${config.sampleRatio}`)
    return startTracing(config)
}

export const tracingMiddleware: MiddlewareHandler = async (c, next) => {
    const { pathname } = new URL(c.req.url)
    if (UNTRACED_PATHS.has(pathname)) {
        await next()
        return
    }
    const route = routeLabel(pathname)
    const callerContext = propagation.extract(context.active(), c.req.raw.headers, {
        get: (headers, key) => headers.get(key) ?? undefined,
        keys: (headers) => [...headers.keys()],
    })
    await trace.getTracer('posthog-mcp').startActiveSpan(
        `${c.req.method} ${route}`,
        {
            kind: SpanKind.SERVER,
            attributes: { [ATTR_HTTP_REQUEST_METHOD]: c.req.method, [ATTR_HTTP_ROUTE]: route },
        },
        callerContext,
        async (span) => {
            try {
                await next()
            } finally {
                span.setAttribute(ATTR_HTTP_RESPONSE_STATUS_CODE, c.res.status)
                if (c.error) {
                    span.recordException(c.error)
                }
                if (c.res.status >= 500) {
                    span.setStatus({ code: SpanStatusCode.ERROR })
                }
                span.end()
            }
        }
    )
}
