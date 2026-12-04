import type { BeforeSendFn } from 'posthog-js'

// A metric prefill link carries SQL that the team wrote, with its literal values.
const MARKERS = ['metricVariables', 'bi_filter', 'metric_prefill', 'appView']
// The options requests of dashboard variables carry queries and selected values, and return query results.
const VARIABLE_OPTIONS_PATH = '/metrics/variable_options'
// The catalog usage and suggested metrics responses return the sample SQL and the drafted definitions of the team's
// queries.
const CATALOG_USAGE_PATH = /\/data_catalog\/(?:usage|metric_suggestions|metrics\/[^/?#]+\/usage)\b/
const NETWORK_PLUGIN = 'rrweb/network@1'

function holdsFilterData(text: string): boolean {
    return MARKERS.some((marker) => text.includes(marker))
}

/** A URL that holds metric variables or BI selections, in any parameter or encoding, keeps only its path, so the queries, options and
 * selected values of the variables stay out of analytics. Other text that holds them is dropped. */
export function redactMetricVariableUrl(text: string): string {
    if (!holdsFilterData(text)) {
        return text
    }
    if (text.startsWith('/') || /^https?:\/\/\S+$/.test(text)) {
        return text.split(/[?#]/)[0]
    }
    return ''
}

function redactArray(value: unknown[], redact: (text: string) => string, seen: WeakSet<object>): unknown[] {
    let copy: unknown[] | null = null
    value.forEach((item, index) => {
        const redacted = redactStrings(item, redact, seen)
        if (redacted !== item) {
            copy ??= [...value]
            copy[index] = redacted
        }
    })
    return copy ?? value
}

function redactEntries(value: object, redact: (text: string) => string, seen: WeakSet<object>): object {
    let copy: Record<string, unknown> | null = null
    for (const [key, item] of Object.entries(value)) {
        const redactedKey = redact(key)
        const redacted = redactStrings(item, redact, seen)
        if (redacted !== item || redactedKey !== key) {
            copy ??= { ...value }
            delete copy[key]
            // Two keys can redact to one, such as two pages that differ only in a redacted param, so lists merge.
            const merged = copy[redactedKey]
            copy[redactedKey] = Array.isArray(merged) && Array.isArray(redacted) ? [...merged, ...redacted] : redacted
        }
    }
    return copy ?? value
}

/** Every string at any depth, keys included, such as `$current_url`, an autocaptured `href`, a request in a replay
 * snapshot, or a page URL keying `$heatmap_data`. A value with nothing to redact is returned as it is, so a large
 * snapshot is not copied. */
export function redactStrings<T>(value: T, redact: (text: string) => string, seen?: WeakSet<object>): T
export function redactStrings(value: unknown, redact: (text: string) => string, seen = new WeakSet<object>()): unknown {
    if (typeof value === 'string') {
        return redact(value)
    }
    if (!value || typeof value !== 'object' || seen.has(value)) {
        return value
    }
    seen.add(value)
    return Array.isArray(value) ? redactArray(value, redact, seen) : redactEntries(value, redact, seen)
}

function holdsVariableData(request: unknown): boolean {
    if (!request || typeof request !== 'object') {
        return false
    }
    const { name, requestBody, responseBody } = request as Record<string, unknown>
    return (
        (typeof name === 'string' &&
            (name.includes(VARIABLE_OPTIONS_PATH) || CATALOG_USAGE_PATH.test(name) || holdsFilterData(name))) ||
        [requestBody, responseBody].some((body) => typeof body === 'string' && holdsFilterData(body))
    )
}

/** Replay records network requests in snapshots. The ones that carry metric variable data are left out, and the
 * SDK's own body scrubbing still applies to the rest. */
function withoutVariableRequests(snapshots: unknown): unknown {
    if (!Array.isArray(snapshots)) {
        return snapshots
    }
    let copy: unknown[] | null = null
    snapshots.forEach((snapshot, index) => {
        const data = snapshot?.data
        const requests = data?.plugin === NETWORK_PLUGIN ? data.payload?.requests : undefined
        if (!Array.isArray(requests) || !requests.some(holdsVariableData)) {
            return
        }
        copy ??= [...snapshots]
        const kept = requests.filter((request) => !holdsVariableData(request))
        copy[index] = { ...snapshot, data: { ...data, payload: { ...data.payload, requests: kept } } }
    })
    return copy ?? snapshots
}

function redactProperties(properties: Record<string, any> | undefined): Record<string, any> | undefined {
    if (!properties) {
        return properties
    }
    const snapshots = properties.$snapshot_data
    const filtered = withoutVariableRequests(snapshots)
    const base = filtered === snapshots ? properties : { ...properties, $snapshot_data: filtered }
    return redactStrings(base, redactMetricVariableUrl)
}

export const redactMetricVariableUrls: BeforeSendFn = (event) =>
    event && {
        ...event,
        properties: redactProperties(event.properties) ?? event.properties,
        $set: redactProperties(event.$set),
        $set_once: redactProperties(event.$set_once),
    }
