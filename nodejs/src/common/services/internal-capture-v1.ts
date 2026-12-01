import { randomUUID } from 'crypto'
import { Counter } from 'prom-client'

import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { FetchResponse, internalFetch } from '~/common/utils/request'
import { delay } from '~/common/utils/utils'

import type { InternalCaptureEvent } from './internal-capture'

/** Ingestion fills `$lib` and `$lib_version` from this only when the event has no `$lib`, so a value the
 * caller set survives. */
export const CDP_CAPTURE_V1_SDK_INFO = 'posthog-cdp/0.1.0'

const ANALYTICS_PATH = '/i/v1/analytics/events'
const AI_PATH = '/i/v1/ai/events'
const AI_EVENT_PREFIX = '$ai_'

const MAX_ATTEMPTS = 3
const RETRY_AFTER_CAP_MS = 1000
const TRANSPORT_RETRY_DELAY_MS = 250
const RETRYABLE_STATUSES = new Set([408, 500, 502, 503, 504])
const DISTINCT_ID_MAX_BYTES = 200
const LOG_INTERVAL_MS = 10_000

const OPTION_FOR_LEGACY_PROPERTY: Record<string, string> = {
    $cookieless_mode: 'cookieless_mode',
    $process_person_profile: 'process_person_profile',
    $product_tour_id: 'product_tour_id',
}

/** Quota drops are expected, and legacy capture answered them with a 200, so they are counted but never logged. */
const QUOTA_DETAILS = new Set([
    'billing_limit_exceeded',
    'events_over_quota',
    'exceptions_over_quota',
    'survey_responses_over_quota',
    'llm_events_over_quota',
])

/** Every per-event `details` value capture v1 sends. Anything else is counted as `other` to keep the label set fixed. */
const KNOWN_DETAILS = new Set([
    ...QUOTA_DETAILS,
    'ai_byte_rate_limited',
    'ai_event_too_big',
    'distinct_id_too_large',
    'dropped_performance_event',
    'event_name_too_long',
    'event_restriction_drop',
    'event_too_big',
    'invalid_event_timestamp',
    'invalid_event_uuid',
    'invalid_options',
    'malformed_event_properties',
    'misrouted_event',
    'missing_distinct_id',
    'missing_event_name',
    'missing_event_uuid',
    'non_historical_import_drop',
    'not_persisted',
    'person_processing_disabled',
    'rejected',
    'invalid_unicode',
])

const requestsCounter = new Counter({
    name: 'cdp_capture_v1_requests_total',
    help: 'Requests CDP sent to capture v1, by lane and by HTTP status or transport failure',
    labelNames: ['lane', 'status'],
})

const eventsCounter = new Counter({
    name: 'cdp_capture_v1_events_total',
    help: 'Final outcome of each CDP event sent to capture v1, by lane, result and capture detail',
    labelNames: ['lane', 'result', 'details'],
})

const retriesCounter = new Counter({
    name: 'cdp_capture_v1_retries_total',
    help: 'Requests CDP sent to capture v1 again, by lane and by what failed',
    labelNames: ['lane', 'reason'],
})

type Lane = 'analytics' | 'ai'

export type InternalCaptureV1Result = 'ok' | 'warning' | 'dropped' | 'failed'

type V1Event = {
    event: string
    uuid: string
    distinct_id: string
    timestamp: string
    session_id?: string
    window_id?: string
    properties: Record<string, any>
    options: Record<string, any>
}

type CaptureResult = { result: string; details?: string }

/** An internal event carries the server's IP, not the user's. GeoIP would turn it into a wrong or
 * placeholder location and write that over the person's real location. */
export function disableGeoipWithoutClientIp(properties: Record<string, any>): Record<string, any> {
    return properties.$ip ? properties : { $geoip_disable: true, ...properties }
}

/** Builds the v1 event, or names why capture would refuse it. A wrong JSON type in a top-level field fails the
 * whole v1 request, so every such field is normalized or checked here. */
export function toV1Event(
    event: InternalCaptureEvent,
    uuid: string,
    now: string
): { event: V1Event } | { invalid: string } {
    if (typeof event.event !== 'string' || event.event.length === 0) {
        return { invalid: 'missing_event_name' }
    }
    const distinctId = normalizeDistinctId(event.distinct_id)
    if (!distinctId) {
        return { invalid: 'missing_distinct_id' }
    }
    if (!event.event.isWellFormed() || !distinctId.isWellFormed()) {
        return { invalid: 'invalid_unicode' }
    }

    // Capture v1 reads `capture_internal` only from the batch. The property is kept because legacy capture stored it
    // on every internal event, and saved queries can filter on it.
    const properties: Record<string, any> = {
        ...disableGeoipWithoutClientIp(event.properties ?? {}),
        capture_internal: true,
    }
    // Skew correction is always off. With it on, capture shifts the timestamp by its own receive time, so a resend
    // is stored with a different timestamp and never collapses with the first copy.
    const options: Record<string, any> = { disable_skew_correction: true }
    delete properties.$ignore_sent_at
    for (const [property, option] of Object.entries(OPTION_FOR_LEGACY_PROPERTY)) {
        const value = properties[property]
        delete properties[property]
        if (value !== undefined && value !== null) {
            options[option] = value
        }
    }

    const v1Event: V1Event = {
        event: event.event,
        uuid,
        distinct_id: distinctId,
        timestamp: event.timestamp ?? now,
        properties,
        options,
    }
    // Only a well-formed string moves to the event field. Any other value stays in `properties`, where capture
    // accepts every JSON value, as legacy capture stores it.
    for (const [property, field] of [
        ['$session_id', 'session_id'],
        ['$window_id', 'window_id'],
    ] as const) {
        const value = properties[property]
        if (typeof value === 'string' && value.isWellFormed()) {
            v1Event[field] = value
            delete properties[property]
        }
    }
    return { event: v1Event }
}

/** Matches legacy capture (`extract_distinct_id_checked` in `rust/common/types/src/event.rs`): a non-string id
 * becomes its JSON text, NUL becomes U+FFFD, and the id is trimmed. It is cut to the byte limit capture v1 enforces
 * instead of the 200 characters legacy capture keeps. */
function normalizeDistinctId(value: unknown): string | undefined {
    if (value === undefined || value === null) {
        return undefined
    }
    const text = (typeof value === 'string' ? value : JSON.stringify(value)).replace(/\0/g, '\uFFFD').trim()
    if (Buffer.byteLength(text, 'utf8') <= DISTINCT_ID_MAX_BYTES) {
        return text
    }
    let bytes = 0
    let end = 0
    for (const char of text) {
        bytes += Buffer.byteLength(char, 'utf8')
        if (bytes > DISTINCT_ID_MAX_BYTES) {
            break
        }
        end += char.length
    }
    return text.slice(0, end).trimEnd()
}

function classifyTransportError(error: unknown): 'timeout' | 'connect_timeout' | 'transport' {
    if ((error as Error)?.name === 'TimeoutError') {
        return 'timeout'
    }
    if ((error as { code?: string })?.code === 'UND_ERR_CONNECT_TIMEOUT') {
        return 'connect_timeout'
    }
    return 'transport'
}

function retryAfterMs(header: string | undefined): number {
    const seconds = Number(header)
    if (!header || !Number.isFinite(seconds) || seconds <= 0) {
        return TRANSPORT_RETRY_DELAY_MS / 2 + Math.random() * (TRANSPORT_RETRY_DELAY_MS / 2)
    }
    return Math.min(seconds * 1000, RETRY_AFTER_CAP_MS)
}

function reportedDetails(details: string | undefined): string {
    return (details ?? '').slice(0, 64)
}

async function readResult(response: FetchResponse, uuid: string): Promise<CaptureResult | undefined> {
    try {
        const entry = parseJSON(await response.text())?.results?.[uuid]
        return typeof entry?.result === 'string' ? entry : undefined
    } catch {
        return undefined
    }
}

/** Allows one log line per key per interval and reports how many it held back, so a capture incident or a quota
 * wave cannot flood the logs while the metrics keep every count. */
export class LogGate {
    private state = new Map<string, { loggedAt: number; suppressed: number }>()

    constructor(
        private intervalMs: number,
        private now: () => number = Date.now
    ) {}

    admit(key: string): number | null {
        const now = this.now()
        const entry = this.state.get(key)
        if (entry && now - entry.loggedAt < this.intervalMs) {
            entry.suppressed++
            return null
        }
        this.state.set(key, { loggedAt: now, suppressed: 0 })
        return entry?.suppressed ?? 0
    }
}

/** Sends CDP's internal events to capture v1, one event per request. It never throws: a caller that awaits it
 * in a Kafka batch would otherwise redeliver the batch and resend every event in it with a new uuid. */
export class InternalCaptureV1Client {
    private analyticsUrl: string
    private aiUrl: string
    private logGate = new LogGate(LOG_INTERVAL_MS)

    private sleep: (ms: number) => Promise<void>
    private timeoutMs: number | undefined

    constructor(
        captureUrl: string,
        aiCaptureUrl: string,
        options: { sleep?: (ms: number) => Promise<void>; timeoutMs?: number } = {}
    ) {
        this.sleep = options.sleep ?? delay
        this.timeoutMs = options.timeoutMs
        // CAPTURE_INTERNAL_URL ends in the legacy `/capture` path, so only its origin is kept.
        const analyticsOrigin = new URL(captureUrl).origin
        this.analyticsUrl = `${analyticsOrigin}${ANALYTICS_PATH}`
        // Capture-analytics still routes `$ai_*` events to the AI topic, so it is the fallback without an AI URL.
        this.aiUrl = aiCaptureUrl ? `${new URL(aiCaptureUrl).origin}${AI_PATH}` : `${analyticsOrigin}${ANALYTICS_PATH}`
    }

    async capture(event: InternalCaptureEvent): Promise<InternalCaptureV1Result> {
        const lane: Lane =
            typeof event.event === 'string' && event.event.startsWith(AI_EVENT_PREFIX) ? 'ai' : 'analytics'
        try {
            return await this.send(event, lane)
        } catch (error) {
            eventsCounter.inc({ lane, result: 'failed', details: 'other' })
            this.warn('unexpected_error', { team_id: event.team_id, lane, error: String(error) })
            return 'failed'
        }
    }

    private async send(event: InternalCaptureEvent, lane: Lane): Promise<InternalCaptureV1Result> {
        const now = new Date().toISOString()
        const built = toV1Event(event, randomUUID(), now)
        if ('invalid' in built) {
            eventsCounter.inc({ lane, result: 'drop', details: built.invalid })
            this.warn(`invalid:${built.invalid}`, { team_id: event.team_id, lane, details: built.invalid })
            return 'dropped'
        }
        const uuid = built.event.uuid
        // The body, and with it the uuid, is reused on every attempt. Both copies of a resend that capture already
        // stored then share a key, and ClickHouse collapses them when it merges.
        const body = JSON.stringify({
            created_at: now,
            capture_internal: true,
            historical_migration: false,
            batch: [built.event],
        })
        const requestId = randomUUID()
        const url = lane === 'ai' ? this.aiUrl : this.analyticsUrl
        const context = { team_id: event.team_id, lane, request_id: requestId }

        for (let attempt = 1; ; attempt++) {
            let response: FetchResponse
            try {
                response = await internalFetch(url, {
                    method: 'POST',
                    headers: {
                        Authorization: `Bearer ${event.team_token}`,
                        'Content-Type': 'application/json',
                        'User-Agent': CDP_CAPTURE_V1_SDK_INFO,
                        'PostHog-Sdk-Info': CDP_CAPTURE_V1_SDK_INFO,
                        'PostHog-Attempt': String(attempt),
                        'PostHog-Request-Id': requestId,
                        'PostHog-Request-Timestamp': new Date().toISOString(),
                    },
                    body,
                    timeoutMs: this.timeoutMs,
                })
            } catch (error) {
                const reason = classifyTransportError(error)
                requestsCounter.inc({ lane, status: reason })
                // A response timeout is not retried: the attempt may already be stored, and each one holds the
                // caller for the full request timeout.
                if (reason !== 'timeout' && attempt < MAX_ATTEMPTS) {
                    retriesCounter.inc({ lane, reason })
                    await this.sleep(retryAfterMs(undefined))
                    continue
                }
                eventsCounter.inc({ lane, result: 'failed', details: 'other' })
                this.warn(`transport:${reason}`, { ...context, attempt, error: String(error) })
                return 'failed'
            }

            const status = response.status
            requestsCounter.inc({ lane, status: String(status) })

            if (status === 200) {
                const result = await readResult(response, uuid)
                if (result?.result === 'retry' && attempt < MAX_ATTEMPTS) {
                    retriesCounter.inc({ lane, reason: 'retry_result' })
                    await this.sleep(retryAfterMs(response.headers['retry-after']))
                    continue
                }
                return this.recordResult(result, context)
            }

            await response.dump()
            if (RETRYABLE_STATUSES.has(status) && attempt < MAX_ATTEMPTS) {
                retriesCounter.inc({ lane, reason: String(status) })
                await this.sleep(retryAfterMs(response.headers['retry-after']))
                continue
            }
            if (status === 402) {
                eventsCounter.inc({ lane, result: 'drop', details: 'billing_limit_exceeded' })
                return 'dropped'
            }
            eventsCounter.inc({ lane, result: 'failed', details: 'other' })
            this.warn(`status:${status}`, { ...context, status, attempt })
            return 'failed'
        }
    }

    private recordResult(
        result: CaptureResult | undefined,
        context: { team_id: number; lane: Lane; request_id: string }
    ): InternalCaptureV1Result {
        const { lane } = context
        if (!result) {
            eventsCounter.inc({ lane, result: 'unknown', details: 'other' })
            this.warn('unreadable_response', context)
            return 'failed'
        }
        const details = result.details && KNOWN_DETAILS.has(result.details) ? result.details : 'other'
        const kind = ['ok', 'warning', 'drop', 'retry'].includes(result.result) ? result.result : 'unknown'
        eventsCounter.inc({ lane, result: kind, details: kind === 'ok' ? 'none' : details })
        switch (kind) {
            case 'ok':
                return 'ok'
            case 'warning':
                return 'warning'
            case 'drop':
                if (!QUOTA_DETAILS.has(details)) {
                    this.warn(`drop:${details}`, { ...context, details: reportedDetails(result.details) })
                }
                return 'dropped'
            default:
                this.warn(`${kind}:${details}`, { ...context, result: kind, details: reportedDetails(result.details) })
                return 'failed'
        }
    }

    private warn(key: string, context: Record<string, unknown>): void {
        const suppressed = this.logGate.admit(key)
        if (suppressed !== null) {
            logger.warn('CDP capture v1 event not stored', { reason: key, suppressed, ...context })
        }
    }
}
