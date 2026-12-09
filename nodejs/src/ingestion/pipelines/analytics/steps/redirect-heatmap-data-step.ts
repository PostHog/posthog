import { Counter } from 'prom-client'

import { HEATMAPS_INGESTION_OUTPUT, HeatmapsIngestionOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { IngestionOutputMessage } from '~/common/outputs/types'
import { UUID7 } from '~/common/utils/utils'
import { ok } from '~/ingestion/framework/results'
import { ProcessingStep } from '~/ingestion/framework/steps'
import { Properties } from '~/plugin-scaffold'
import { EventHeaders, IncomingEvent, PipelineEvent } from '~/types'

const HEATMAP_EVENT = '$$heatmap'

// Keep in sync with `create_heatmap_redirect` in rust/capture/src/events/analytics.rs.
const REDIRECTED_PROPERTY_KEYS = [
    '$heatmap_data',
    '$viewport_height',
    '$viewport_width',
    '$session_id',
    '$prev_pageview_pathname',
    '$prev_pageview_max_scroll',
    '$current_url',
    '$raw_user_agent',
    '$ip',
    '$host',
    '$timezone',
    '$cookieless_extra',
    '$cookieless_mode',
] as const

export const heatmapRedirectsTotal = new Counter({
    name: 'ingestion_heatmap_redirects_total',
    help: 'Unsplit events carrying heatmap data, by outcome of the heatmap split',
    labelNames: ['outcome'],
})

/** Same test as capture's `has_heatmap_data`. */
export function hasHeatmapData(properties: Properties | undefined): boolean {
    if (!properties) {
        return false
    }
    return (
        Object.hasOwn(properties, '$heatmap_data') ||
        (Object.hasOwn(properties, '$prev_pageview_pathname') && Object.hasOwn(properties, '$current_url'))
    )
}

export function buildHeatmapRedirect(
    event: PipelineEvent,
    headers: EventHeaders
): (IngestionOutputMessage & { key: string }) | null {
    const token = headers.token
    if (!token || !event.distinct_id) {
        return null
    }

    const source = event.properties ?? {}
    const properties: Properties = {}
    for (const key of REDIRECTED_PROPERTY_KEYS) {
        if (Object.hasOwn(source, key)) {
            properties[key] = source[key]
        }
    }

    const timestampMs = event.timestamp ? Date.parse(event.timestamp) : NaN
    // Floors a pre-epoch timestamp, as capture does.
    const uuid = new UUID7(Number.isFinite(timestampMs) ? Math.max(0, timestampMs) : undefined).toString()
    const isCookieless = source.$cookieless_mode === true

    const data = {
        event: HEATMAP_EVENT,
        distinct_id: event.distinct_id,
        properties,
        timestamp: event.timestamp,
        offset: event.offset,
    }
    const value = {
        uuid,
        distinct_id: event.distinct_id,
        ip: event.ip,
        data: JSON.stringify(data),
        now: event.now,
        sent_at: event.sent_at,
        token,
        event: HEATMAP_EVENT,
        timestamp: event.timestamp,
        ...(isCookieless ? { is_cookieless_mode: true } : {}),
    }

    const redirectHeaders: Record<string, string> = {
        token,
        distinct_id: event.distinct_id,
        event: HEATMAP_EVENT,
        uuid,
    }
    if (headers.timestamp) {
        redirectHeaders.timestamp = headers.timestamp
    }
    if (headers.now) {
        redirectHeaders.now = headers.now.toISOString()
    }

    return {
        value: Buffer.from(JSON.stringify(value)),
        key: `${token}:${isCookieless ? event.ip : event.distinct_id}`,
        headers: redirectHeaders,
    }
}

/**
 * Splits heatmap data into a `$$heatmap` event, as legacy capture does, for events without the
 * `skip_heatmap_processing` header (capture v1). Keeps scroll depth: web analytics reads it.
 */
export function createRedirectHeatmapDataStep<T extends { headers: EventHeaders; event: IncomingEvent }>(
    outputs: IngestionOutputs<HeatmapsIngestionOutput>
): ProcessingStep<T, T> {
    return function redirectHeatmapDataStep(input) {
        const { headers } = input
        const event = input.event.event

        if (headers.skip_heatmap_processing || event.event === HEATMAP_EVENT || !hasHeatmapData(event.properties)) {
            return Promise.resolve(ok(input))
        }

        const redirect = buildHeatmapRedirect(event, headers)
        if (!redirect) {
            // Capture skips the redirect without a distinct id.
            heatmapRedirectsTotal.labels({ outcome: 'not_redirected' }).inc()
            return Promise.resolve(ok(input))
        }

        const { $heatmap_data: _heatmapData, ...properties } = event.properties!
        heatmapRedirectsTotal.labels({ outcome: 'redirected' }).inc()
        return Promise.resolve(
            ok({ ...input, event: { ...input.event, event: { ...event, properties } } }, [
                outputs.produce(HEATMAPS_INGESTION_OUTPUT, redirect),
            ])
        )
    }
}
