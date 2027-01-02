import type { BeforeSendFn } from 'posthog-js'

import { redactStrings } from './metricVariableUrlRedaction'

// The v2 dashboard keeps picked filter values, such as a person's email, in its URL so a shared link shows the same
// view. A URL inside a param percent-encodes the separators.
// The list page and its boards API keep the search text and picked owners the same way.
const FILTER_VALUES = /((?:[?&#]|%(?:25)?(?:3F|26|23))(?:filters|search|created_by)(?:=|%(?:25)?3D))[^&#"\s]*/gi

export function redactDashboardV2Url(text: string): string {
    return /dashboards?[-_]v2/i.test(text) ? text.replace(FILTER_VALUES, '$1redacted') : text
}

// The board's queries carry the same values in their bodies, so replay leaves those requests out.
const QUERY_BATCH_PATH = '/dashboard_v2/query_batch'

function withoutQueryBatchRequests(snapshots: unknown): unknown {
    if (!Array.isArray(snapshots)) {
        return snapshots
    }
    let copy: unknown[] | null = null
    snapshots.forEach((snapshot, index) => {
        const data = snapshot?.data
        const requests = data?.plugin === 'rrweb/network@1' ? data.payload?.requests : undefined
        const isBatch = (request: { name?: unknown }): boolean =>
            typeof request?.name === 'string' && request.name.includes(QUERY_BATCH_PATH)
        if (!Array.isArray(requests) || !requests.some(isBatch)) {
            return
        }
        copy ??= [...snapshots]
        const kept = requests.filter((request) => !isBatch(request))
        copy[index] = { ...snapshot, data: { ...data, payload: { ...data.payload, requests: kept } } }
    })
    return copy ?? snapshots
}

function redactProperties(properties: Record<string, any> | undefined): Record<string, any> | undefined {
    if (!properties) {
        return properties
    }
    const snapshots = properties.$snapshot_data
    const filtered = withoutQueryBatchRequests(snapshots)
    return redactStrings(
        filtered === snapshots ? properties : { ...properties, $snapshot_data: filtered },
        redactDashboardV2Url
    )
}

/** Covers `$current_url` on every event, autocaptured links, the page and request URLs that replay records, and the
 * query requests replay records. */
export const redactDashboardV2Urls: BeforeSendFn = (event) =>
    event && {
        ...event,
        properties: redactProperties(event.properties) ?? event.properties,
        $set: redactStrings(event.$set, redactDashboardV2Url),
        $set_once: redactStrings(event.$set_once, redactDashboardV2Url),
    }
