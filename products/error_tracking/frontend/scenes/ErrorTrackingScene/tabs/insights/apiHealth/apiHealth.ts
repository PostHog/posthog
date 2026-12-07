import { normalizeBucket } from 'lib/utils/timeBuckets'

import { PropertyOperator } from '~/types'

import { BandFilter } from '../releaseBreakdown'

export const MAX_ENDPOINT_ROWS = 200

export interface EndpointIdentity {
    method: string | null
    /** The route template, or the path with its identifier segments folded into ":id". */
    route: string
}

export interface EndpointSummaryRow extends EndpointIdentity {
    /** The route came from the framework's own URL rule, not from a rebuilt path. */
    fromTemplate: boolean
    exceptions: number
    previousExceptions: number
    affectedUsers: number
    issues: number
    topExceptionType: string | null
}

export interface EndpointSeriesRow extends EndpointIdentity {
    counts: number[]
}

export interface Endpoint extends EndpointSummaryRow {
    key: string
    counts: number[]
    /** Change in exceptions against the previous period, as a percentage. Null when that period had none. */
    changePct: number | null
    filters: BandFilter[]
}

const REGEX_SPECIAL_CHARACTERS = /[.*+?^${}()|[\]\\]/g

function emptyToNull(value: unknown): string | null {
    const text = String(value ?? '')
    return text === '' ? null : text
}

function endpointKey({ method, route }: EndpointIdentity): string {
    return `${method ?? ''}\0${route}`
}

export function routeToPathRegex(route: string): string {
    const pattern = route
        .split('/')
        .map((segment) => (segment === ':id' ? '[^/]+' : segment.replace(REGEX_SPECIAL_CHARACTERS, '\\$&')))
        .join('/')
    return `^${pattern}$`
}

/**
 * The filters that narrow the tab to one endpoint. A framework route is matched as reported. A
 * rebuilt route never appears on an event, so it is matched as a pattern over the raw path instead.
 */
export function endpointFilters(endpoint: EndpointIdentity & { fromTemplate: boolean }): BandFilter[] {
    return [
        { key: '$request_method', value: endpoint.method },
        endpoint.fromTemplate
            ? { key: '$request_route', value: endpoint.route }
            : { key: '$request_path', value: routeToPathRegex(endpoint.route), operator: PropertyOperator.Regex },
    ]
}

export function parseEndpointSummaryRows(rawRows: unknown[][]): EndpointSummaryRow[] {
    return rawRows.map((row) => ({
        method: emptyToNull(row[0]),
        route: String(row[1] ?? ''),
        fromTemplate: Boolean(Number(row[2] ?? 0)),
        exceptions: Number(row[3] ?? 0),
        previousExceptions: Number(row[4] ?? 0),
        affectedUsers: Number(row[5] ?? 0),
        issues: Number(row[6] ?? 0),
        topExceptionType: emptyToNull(row[7]),
    }))
}

export function parseEndpointSeriesRows(rawRows: unknown[][], bucketKeys: string[]): EndpointSeriesRow[] {
    const bucketIndex = new Map(bucketKeys.map((key, index) => [key, index]))
    return rawRows.map((row) => {
        const counts = bucketKeys.map(() => 0)
        for (const pair of (row[2] ?? []) as [unknown, unknown][]) {
            const index = bucketIndex.get(normalizeBucket(pair[0]))
            if (index !== undefined) {
                counts[index] += Number(pair[1] ?? 0)
            }
        }
        return { method: emptyToNull(row[0]), route: String(row[1] ?? ''), counts }
    })
}

export function buildEndpoints(
    summaryRows: EndpointSummaryRow[],
    seriesRows: EndpointSeriesRow[],
    bucketCount: number
): Endpoint[] {
    const countsByKey = new Map(seriesRows.map((row) => [endpointKey(row), row.counts]))
    return [...summaryRows]
        .sort((a, b) => b.exceptions - a.exceptions)
        .map((row) => {
            const key = endpointKey(row)
            return {
                ...row,
                key,
                counts: countsByKey.get(key) ?? Array.from({ length: bucketCount }, () => 0),
                changePct:
                    row.previousExceptions > 0
                        ? ((row.exceptions - row.previousExceptions) / row.previousExceptions) * 100
                        : null,
                filters: endpointFilters(row),
            }
        })
}
