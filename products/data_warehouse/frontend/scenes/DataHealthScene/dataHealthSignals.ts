import { urls } from 'scenes/urls'

import type { EndpointResponseApi } from 'products/endpoints/frontend/generated/api.schemas'
import type { ExternalDataDestinationApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

import type { DataHealthIssueApi } from '../../generated/api.schemas'

export type DataHealthSignalKey = 'syncs' | 'views' | 'endpoints' | 'destinations'

/** Why a signal has no rows: `forbidden` is a 403, which a retry does not fix. */
export type DataHealthLoadError = 'failed' | 'forbidden'

/** One failing item, in the same shape for every signal so one table renders them all. */
export interface DataHealthRow {
    key: string
    name: string
    /** What the item is, for example "Sync · Stripe". */
    kind: string | null
    status: string
    error: string | null
    /** The time the signal's table column names. The meaning differs per signal. */
    at: string | null
    url: string | null
}

export interface DataHealthSignal {
    key: DataHealthSignalKey
    /** Null until the signal's data has answered, so "nothing failing" is never shown for data still in flight. */
    rows: DataHealthRow[] | null
    error: DataHealthLoadError | null
    /** Only part of the list was checked, so the count can be low. */
    truncated: boolean
}

// `data_health_issues` also returns `destination` (batch exports and CDP destinations) and `transformation`.
// Those belong to the Automate pane, so this page leaves them out.
const SYNC_ISSUE_TYPES = new Set(['external_data_sync', 'source'])
const VIEW_ISSUE_TYPE = 'materialized_view'

const SYNC_KIND_LABELS: Record<string, string> = { external_data_sync: 'Sync', source: 'Source' }

const DESTINATION_KIND_LABELS: Record<string, string> = { PostHogWarehouse: 'PostHog warehouse' }

export function syncRows(issues: DataHealthIssueApi[]): DataHealthRow[] {
    return issues
        .filter((issue) => SYNC_ISSUE_TYPES.has(issue.type))
        .map((issue) => {
            const kind = SYNC_KIND_LABELS[issue.type]
            return {
                key: `${issue.type}-${issue.id}`,
                name: issue.name,
                kind:
                    issue.type === 'external_data_sync' && issue.source_type ? `${kind} · ${issue.source_type}` : kind,
                status: issue.status,
                error: issue.error,
                // For a sync, `failed_at` is the last successful sync. For a source it is the last edit, which says nothing about the failure.
                at: issue.type === 'external_data_sync' ? issue.failed_at : null,
                url: issue.url,
            }
        })
}

/** Saved queries that back an endpoint. Their failures show under endpoints, so they are not counted twice. */
export function endpointSavedQueryIds(endpoints: EndpointResponseApi[]): Set<string> {
    const ids = new Set<string>()
    for (const endpoint of endpoints) {
        if (endpoint.materialization.saved_query_id) {
            ids.add(endpoint.materialization.saved_query_id)
        }
    }
    return ids
}

export function viewRows(issues: DataHealthIssueApi[], endpointBackedIds: Set<string>): DataHealthRow[] {
    return issues
        .filter((issue) => issue.type === VIEW_ISSUE_TYPE && !endpointBackedIds.has(issue.id))
        .map((issue) => ({
            key: `${issue.type}-${issue.id}`,
            name: issue.name,
            kind: null,
            status: issue.status,
            error: issue.error,
            at: issue.failed_at,
            url: issue.url,
        }))
}

export function endpointRows(endpoints: EndpointResponseApi[]): DataHealthRow[] {
    // The API clears `error` once a materialization completes, so a non-empty error means the latest attempt failed.
    return endpoints
        .filter((endpoint) => endpoint.is_active && !!endpoint.materialization.error)
        .map((endpoint) => ({
            key: `endpoint-${endpoint.id}`,
            name: endpoint.name,
            kind: `Version ${endpoint.current_version}`,
            status: endpoint.materialization.status ?? 'failed',
            error: endpoint.materialization.error ?? null,
            at: endpoint.materialization.last_materialized_at ?? null,
            url: urls.endpoint(endpoint.name),
        }))
}

export function destinationRows(destinations: ExternalDataDestinationApi[]): DataHealthRow[] {
    return destinations
        .filter((destination) => destination.status !== 'healthy')
        .sort((a, b) => (b.latest_error_at ?? '').localeCompare(a.latest_error_at ?? ''))
        .map((destination) => ({
            key: `destination-${destination.id}`,
            name: destination.name,
            kind: DESTINATION_KIND_LABELS[destination.type] ?? destination.type,
            status: destination.status,
            error: destination.latest_error,
            at: destination.latest_error_at,
            url: urls.warehouseDestination(destination.id),
        }))
}
