import {
    type Attributes,
    context,
    diag,
    DiagConsoleLogger,
    DiagLogLevel,
    propagation,
    SpanKind,
    SpanStatusCode,
    trace,
    TraceFlags,
} from '@opentelemetry/api'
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
    ATTR_SERVER_ADDRESS,
    ATTR_SERVER_PORT,
    ATTR_URL_FULL,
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
const TRACEPARENT_HEADER = 'traceparent'

function parseSampleRatio(value: string | undefined): number {
    const ratio = Number(value)
    return Number.isFinite(ratio) ? Math.min(Math.max(ratio, 0), 1) : 0
}

export function tracingConfigFromEnv(env: Record<string, string | undefined>): TracingConfig | null {
    const endpoint = env.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT || env.OTEL_EXPORTER_OTLP_ENDPOINT
    if (!endpoint || env.OTEL_SDK_DISABLED?.toLowerCase() === 'true') {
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

// Any client on the internet chooses the sampled flag and the trace id of its `traceparent`. The
// ratio applies to every request whatever the flag says, and the decision ignores the trace id, so
// that callers can neither raise nor suppress the span volume.
function requestSampler(sampleRatio: number): Sampler {
    const randomSampler: Sampler = {
        shouldSample: () => ({
            decision: Math.random() < sampleRatio ? SamplingDecision.RECORD_AND_SAMPLED : SamplingDecision.NOT_RECORD,
        }),
        toString: () => `RandomSampler{${sampleRatio}}`,
    }
    return new ParentBasedSampler({
        root: randomSampler,
        remoteParentSampled: randomSampler,
        remoteParentNotSampled: randomSampler,
    })
}

// Paths, query strings, user agents, exception messages and stacks can carry tokens, customer-defined
// names and caller-supplied text. The undici instrumentation records exceptions after any hook could
// run, so the spans are scrubbed on their way to the exporter, keeping the error status code and
// only the attributes named here.
const EXPORTED_ATTRIBUTES = [
    ATTR_HTTP_REQUEST_METHOD,
    ATTR_HTTP_ROUTE,
    ATTR_HTTP_RESPONSE_STATUS_CODE,
    ATTR_SERVER_ADDRESS,
    ATTR_SERVER_PORT,
]

function redactingProcessor(delegate: SpanProcessor): SpanProcessor {
    return {
        onStart: (span, parentContext) => delegate.onStart(span, parentContext),
        onEnd: (span) => {
            const attributes: Attributes = {}
            for (const key of EXPORTED_ATTRIBUTES) {
                if (span.attributes[key] !== undefined) {
                    attributes[key] = span.attributes[key]
                }
            }
            const url = span.attributes[ATTR_URL_FULL]
            if (typeof url === 'string' && URL.canParse(url)) {
                attributes[ATTR_URL_FULL] = new URL(url).origin
            }
            delegate.onEnd(
                Object.create(span, {
                    attributes: { value: attributes },
                    events: { value: [] },
                    status: { value: { code: span.status.code } },
                })
            )
        },
        forceFlush: () => delegate.forceFlush(),
        shutdown: () => delegate.shutdown(),
    }
}

// A request this service did not sample sends no `traceparent`, so the API keeps its own sampling
// decision for it instead of following an unsampled parent.
function activeSpanIsSampled(): boolean {
    const traceFlags = trace.getActiveSpan()?.spanContext().traceFlags ?? TraceFlags.NONE
    return (traceFlags & TraceFlags.SAMPLED) !== 0
}

export function startTracing(
    config: TracingConfig,
    spanProcessor: SpanProcessor = new BatchSpanProcessor(new OTLPTraceExporter({ url: config.endpoint }))
): Tracing {
    const provider = new NodeTracerProvider({
        resource: resourceFromAttributes({ [ATTR_SERVICE_NAME]: config.serviceName }),
        sampler: requestSampler(config.sampleRatio),
        spanProcessors: [redactingProcessor(spanProcessor)],
    })
    provider.register()
    const apiOrigins = new Set(config.apiOrigins)
    const unregisterInstrumentations = registerInstrumentations({
        tracerProvider: provider,
        instrumentations: [
            new UndiciInstrumentation({
                ignoreRequestHook: (request) => !apiOrigins.has(request.origin) || !activeSpanIsSampled(),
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
            diag.disable()
        },
    }
}

export function initTracing(env: Record<string, string | undefined> = process.env): Tracing | null {
    const config = tracingConfigFromEnv(env)
    if (!config) {
        return null
    }
    console.info(`[MCP] Tracing enabled at a sample ratio of ${config.sampleRatio}`)
    diag.setLogger(new DiagConsoleLogger(), DiagLogLevel.WARN)
    try {
        return startTracing(config)
    } catch {
        console.error('[MCP] Tracing disabled: the collector exporter failed to initialize')
        return null
    }
}

export const tracingMiddleware: MiddlewareHandler = async (c, next) => {
    const { pathname } = new URL(c.req.url)
    if (UNTRACED_PATHS.has(pathname)) {
        await next()
        return
    }
    const route = routeLabel(pathname)
    // Only `traceparent` is read, so public `baggage` and `tracestate` never reach a parser or the API.
    const callerContext = propagation.extract(context.active(), c.req.raw.headers, {
        get: (headers, key) => (key === TRACEPARENT_HEADER ? (headers.get(key) ?? undefined) : undefined),
        keys: () => [TRACEPARENT_HEADER],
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
