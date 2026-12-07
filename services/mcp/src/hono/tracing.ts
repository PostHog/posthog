import { context, propagation, SpanKind, SpanStatusCode, trace } from '@opentelemetry/api'
import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-grpc'
import { registerInstrumentations } from '@opentelemetry/instrumentation'
import { UndiciInstrumentation } from '@opentelemetry/instrumentation-undici'
import { resourceFromAttributes } from '@opentelemetry/resources'
import {
    BatchSpanProcessor,
    NodeTracerProvider,
    ParentBasedSampler,
    type Sampler,
    SamplingDecision,
    type SpanProcessor,
} from '@opentelemetry/sdk-trace-node'
import {
    ATTR_HTTP_REQUEST_METHOD,
    ATTR_HTTP_RESPONSE_STATUS_CODE,
    ATTR_HTTP_ROUTE,
    ATTR_SERVICE_NAME,
    ATTR_URL_FULL,
    ATTR_URL_QUERY,
} from '@opentelemetry/semantic-conventions'
import { type MiddlewareHandler } from 'hono'

import { getCustomApiBaseUrl, POSTHOG_EU_BASE_URL, POSTHOG_US_BASE_URL } from '@/lib/constants'

import { routeLabel } from './metrics'

export type TracingConfig = {
    endpoint: string
    serviceName: string
    sampleRatio: number
    apiOrigins: string[]
}

export type Tracing = {
    shutdown: () => Promise<void>
}

const DEFAULT_SERVICE_NAME = 'posthog-mcp'
const UNTRACED_PATHS = new Set(['/health', '/healthz', '/readyz', '/metrics'])
const SHUTDOWN_FLUSH_TIMEOUT_MS = 5000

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
        apiOrigins: [POSTHOG_US_BASE_URL, POSTHOG_EU_BASE_URL, getCustomApiBaseUrl()]
            .filter((url): url is string => url !== undefined && URL.canParse(url))
            .map((url) => new URL(url).origin),
    }
}

// Any client on the internet can send `traceparent` with the sampled flag set, and chooses the
// trace id. The ratio applies to those requests too, and the decision ignores the trace id, so that
// callers cannot raise the span volume above the configured share.
function requestSampler(sampleRatio: number): Sampler {
    const randomSampler: Sampler = {
        shouldSample: () => ({
            decision: Math.random() < sampleRatio ? SamplingDecision.RECORD_AND_SAMPLED : SamplingDecision.NOT_RECORD,
        }),
        toString: () => `RandomSampler{${sampleRatio}}`,
    }
    return new ParentBasedSampler({ root: randomSampler, remoteParentSampled: randomSampler })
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
    const apiOrigins = new Set(config.apiOrigins)
    const unregisterInstrumentations = registerInstrumentations({
        tracerProvider: provider,
        instrumentations: [
            new UndiciInstrumentation({
                requireParentforSpans: true,
                ignoreRequestHook: (request) => !apiOrigins.has(request.origin),
                // Query strings can carry tokens and user data, so only the origin and path are exported.
                requestHook: (span, request) => {
                    span.setAttribute(ATTR_URL_FULL, `${request.origin}${request.path.split('?')[0]}`)
                    span.setAttribute(ATTR_URL_QUERY, '')
                },
            }),
        ],
    })
    return {
        shutdown: async () => {
            unregisterInstrumentations()
            let timer: NodeJS.Timeout | undefined
            const timeout = new Promise<void>((resolve) => {
                timer = setTimeout(resolve, SHUTDOWN_FLUSH_TIMEOUT_MS)
            })
            await Promise.race([provider.shutdown(), timeout]).finally(() => clearTimeout(timer))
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
                if (c.res.status >= 500) {
                    span.setStatus({ code: SpanStatusCode.ERROR })
                }
                span.end()
            }
        }
    )
}
