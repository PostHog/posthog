import { combineUrl } from 'kea-router'

import { type TraceLinkParams, traceUrl } from 'lib/components/ViewTraceButton/traceUrl'
import { Dayjs, dayjs } from 'lib/dayjs'
import { urls } from 'scenes/urls'

import type { DateRange } from '~/queries/schema/schema-general'

/** Absolute, shareable URL for a trace view. */
export function absoluteTraceUrl(params: TraceLinkParams): string {
    return urls.absolute(traceUrl(params))
}

/**
 * Spans for one service over a window — the pivot other products offer when they know a service
 * and a time range but no trace id. The service goes in as a list because `tracingSceneLogic`
 * reads it back through `parseTagsFilter`, which splits a bare string on commas.
 */
export function tracingUrlForService(serviceName: string, { dateRange }: { dateRange?: DateRange } = {}): string {
    return combineUrl(urls.tracing(), {
        serviceNames: [serviceName],
        ...(dateRange ? { dateRange: JSON.stringify(dateRange) } : {}),
    }).url
}

/** Spans of one replay session, matched server-side on every session-id key the team reads. */
export function tracingUrlForSession(sessionId: string, { dateRange }: { dateRange?: DateRange } = {}): string {
    return combineUrl(urls.tracing(), {
        sessionId,
        ...(dateRange ? { dateRange: JSON.stringify(dateRange) } : {}),
    }).url
}

/** How far a recording's trace window reaches past its first and last snapshot. */
export const RECORDING_TRACE_WINDOW_PADDING_MINUTES = 5

/**
 * Spans of one recording, over the recording's time span padded on both sides, because requests that
 * start just before the first snapshot or finish after the last one still belong to the session.
 */
export function tracingUrlForRecording(sessionId: string, start: Dayjs, end: Dayjs): string {
    return tracingUrlForSession(sessionId, {
        dateRange: {
            date_from: start.subtract(RECORDING_TRACE_WINDOW_PADDING_MINUTES, 'minute').toISOString(),
            date_to: end.add(RECORDING_TRACE_WINDOW_PADDING_MINUTES, 'minute').toISOString(),
        },
    })
}

/** The product's docs, linked from the empty states and from surfaces that need instrumenting. */
export const TRACING_DOCS_URL = 'https://posthog.com/docs/tracing'

/** The window a `ts`-hinted cold load queries: ±1h is generous for any single trace's spans. */
export const TRACE_LOOKUP_WINDOW_HOURS = 1

export function traceLookupDateRange(ts: string): { date_from: string; date_to: string } {
    return {
        date_from: dayjs(ts).subtract(TRACE_LOOKUP_WINDOW_HOURS, 'hour').toISOString(),
        date_to: dayjs(ts).add(TRACE_LOOKUP_WINDOW_HOURS, 'hour').toISOString(),
    }
}

// A ts hint (from a shared/cold link) bounds the lookup tightly around the trace. Without one, the
// lookup sends no date range, so the backend finds the trace by id in all retained spans instead of
// only in the scene's current window. Guard validity: a hand-edited/corrupted ts would otherwise make
// dayjs throw on toISOString().
export function resolveTraceLookupRange(
    ts: string | null | undefined
): { date_from: string; date_to: string } | undefined {
    return ts && dayjs(ts).isValid() ? traceLookupDateRange(ts) : undefined
}
