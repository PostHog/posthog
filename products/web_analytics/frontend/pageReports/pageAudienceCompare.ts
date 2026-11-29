import { WEB_ANALYTICS_DEFAULT_QUERY_TAGS } from 'scenes/web-analytics/common'

import {
    NodeKind,
    WebAgentAnalyticsQuery,
    WebAgentAnalyticsQueryResponse,
    WebAgentAnalyticsQueryType,
    WebPageDirectoryQuery,
    WebPageDirectoryValue,
} from '~/queries/schema/schema-general'

export const NOT_FOUND_PATHS_LIMIT = 10

export interface PageAudienceCompare {
    humanVisitors: WebPageDirectoryValue
    humanViews: WebPageDirectoryValue
    agentClients: WebPageDirectoryValue
    agentRequests: WebPageDirectoryValue
    agentFamilies: number
    agentNames: string[]
    agentMarkdownRequests: number
    agentNotFound: number
}

export interface AgentNotFoundPath {
    path: string
    agentRequests: number
    agentFamilies: number
    agentNames: string[]
    humanRequests: number
    lastSeen: string | null
}

export type PageAudienceQueryType =
    | WebAgentAnalyticsQueryType.PageAudience
    | WebAgentAnalyticsQueryType.PageNotFoundPaths

export const buildPageAudienceCompareQuery = (
    baseQuery: WebPageDirectoryQuery,
    pageKey: string,
    queryType: PageAudienceQueryType
): WebAgentAnalyticsQuery => ({
    kind: NodeKind.WebAgentAnalyticsQuery,
    queryType,
    pageKeys: [pageKey],
    dateRange: baseQuery.dateRange,
    compareFilter: baseQuery.compareFilter,
    filterTestAccounts: baseQuery.filterTestAccounts,
    doPathCleaning: baseQuery.doPathCleaning,
    properties: baseQuery.properties,
    tags: WEB_ANALYTICS_DEFAULT_QUERY_TAGS,
    ...(queryType === WebAgentAnalyticsQueryType.PageNotFoundPaths ? { limit: NOT_FOUND_PATHS_LIMIT } : {}),
    ...(baseQuery.webQueryModifiers ? { webQueryModifiers: baseQuery.webQueryModifiers } : {}),
})

const rowsByColumn = (response: WebAgentAnalyticsQueryResponse): Record<string, unknown>[] => {
    const columns = (response.columns ?? []) as string[]
    return (response.results ?? []).map((row) =>
        Object.fromEntries(columns.map((column, index) => [column, (row as unknown[])[index]]))
    )
}

const toNumber = (value: unknown): number => (typeof value === 'number' ? value : Number(value ?? 0) || 0)
const toNames = (value: unknown): string[] => (Array.isArray(value) ? value.map(String) : [])

const compared = (
    row: Record<string, unknown> | undefined,
    column: string,
    hasPrevious: boolean
): WebPageDirectoryValue => ({
    current: toNumber(row?.[column]),
    previous: hasPrevious ? toNumber(row?.[`${column}_prev`]) : null,
})

/** A page with no traffic in either period returns no row, which reads as zero on both sides. */
export const parsePageAudienceCompare = (
    response: WebAgentAnalyticsQueryResponse,
    hasPrevious: boolean
): PageAudienceCompare => {
    const row = rowsByColumn(response)[0]
    return {
        humanVisitors: compared(row, 'human_visitors', hasPrevious),
        humanViews: compared(row, 'human_views', hasPrevious),
        agentClients: compared(row, 'agent_clients', hasPrevious),
        agentRequests: compared(row, 'agent_requests', hasPrevious),
        agentFamilies: toNumber(row?.agent_families),
        agentNames: toNames(row?.agent_names),
        agentMarkdownRequests: toNumber(row?.agent_md_requests),
        agentNotFound: toNumber(row?.agent_not_found),
    }
}

export const parseAgentNotFoundPaths = (response: WebAgentAnalyticsQueryResponse): AgentNotFoundPath[] =>
    rowsByColumn(response).map((row) => ({
        path: String(row.path ?? ''),
        agentRequests: toNumber(row.agent_not_found),
        agentFamilies: toNumber(row.agent_families),
        agentNames: toNames(row.agent_names),
        humanRequests: toNumber(row.human_not_found),
        lastSeen: typeof row.last_seen === 'string' ? row.last_seen : null,
    }))

export const formatAgentsPerHumanView = (compare: PageAudienceCompare): string | null => {
    if (compare.humanViews.current <= 0 || compare.agentRequests.current <= 0) {
        return null
    }
    const ratio = compare.agentRequests.current / compare.humanViews.current
    return (ratio >= 10 ? Math.round(ratio) : Math.round(ratio * 10) / 10).toLocaleString()
}

/** Null when the host would carry the link to another origin, such as `site.com@other.com`. */
export const notFoundPathUrl = (host: string | null, path: string): string | null => {
    if (!host || !path.startsWith('/')) {
        return null
    }
    try {
        const url = new URL(`https://${host}${path}`)
        return url.host === host.toLowerCase() && !url.username && !url.password ? url.href : null
    } catch {
        return null
    }
}
