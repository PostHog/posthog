import { humanFriendlyLargeNumber } from 'lib/utils/numbers'

import { BillingType } from '~/types'

type UsageSummary = BillingType['usage_summary']

export interface McpEventsUsage {
    mcpEvents: number
    totalEvents: number
    description: string
}

const periodUsage = (summary: UsageSummary, key: string): number | null => {
    const component = summary?.[key]
    return component?.usage == null ? null : component.usage + (component.todays_usage ?? 0)
}

const formatShare = (share: number): string => (share > 0 && share < 1 ? '<1%' : `${Math.round(share)}%`)

export const getMcpEventsUsage = (summary: UsageSummary): McpEventsUsage | null => {
    const mcpEvents = periodUsage(summary, 'mcp_events')
    const totalEvents = periodUsage(summary, 'events')
    if (!mcpEvents || !totalEvents) {
        return null
    }
    return {
        mcpEvents,
        totalEvents,
        description: `Includes ${humanFriendlyLargeNumber(mcpEvents)} MCP analytics events (${formatShare(
            (mcpEvents / totalEvents) * 100
        )})`,
    }
}
