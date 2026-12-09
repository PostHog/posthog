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

// Kept in sync with HEATMAP_PROPERTY_KEYS and the `$cookieless_mode` copy in
// `create_heatmap_redirect` (rust/capture/src/events/analytics.rs), which builds the same
// `$$heatmap` event for the legacy endpoints. The heatmaps pipeline reads the heatmap keys, and its
// cookieless step needs the identity keys to hash the distinct id.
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
    help: 'Events without the skip_heatmap_processing header that carried heatmap data, by what the analytics lane did with it',
    labelNames: ['outcome'],
})

/** Same test as `has_heatmap_data` in capture: an explicit payload, or the scroll depth of the previous pageview. */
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
    // Capture floors a pre-epoch timestamp to the epoch rather than wrapping the UUID's time field.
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
 * Splits heatmap data out of an event the way legacy capture does, for events capture did not
 * split. Capture v1 never reads `properties`, so its events arrive without the
 * `skip_heatmap_processing` header that marks a legacy event as already split. The step sends a
 * `$$heatmap` event to the heatmaps pipeline and removes `$heatmap_data` from the event. It keeps
 * the scroll depth properties, because web analytics queries read them from the event.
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
            // Capture builds no redirect for an event without a distinct id and leaves it unchanged.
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
