import type { App } from '@modelcontextprotocol/ext-apps'
import { useEffect } from 'react'

import type { HomeBriefing } from '../../apps/home-data'
import { deltaDescription, formatMetricValue, kpiMetrics, metricDelta } from './briefing/briefing-format'

export interface HomeContextView {
    projectId: number
    projectName: string
    firstEvent: boolean
    briefing: HomeBriefing | null
    dashboard: { id: number; name: string } | null
}

// Page paths, sources and event names come from anyone who visits the user's site, so they stay out of the
// model's context. The model can still query them when the user asks.
export function homeModelContext({ projectId, projectName, firstEvent, briefing, dashboard }: HomeContextView): string {
    const lines = [`The user has PostHog home open for the project "${projectName}" (project ID ${projectId}).`]
    if (firstEvent) {
        lines.push(`PostHog project ${projectId} received its first event, so event queries can return rows.`)
    }
    if (briefing) {
        lines.push('', `${briefing.period_label}, compared with the period before:`)
        for (const metric of kpiMetrics(briefing)) {
            const delta = metricDelta(metric.change, metric.higher_is_better)
            const change = delta ? ` (${deltaDescription(delta)})` : ''
            lines.push(`- ${metric.label}: ${formatMetricValue(metric.value, metric.format)}${change}`)
        }
    }
    if (dashboard) {
        lines.push('', `The page shows the dashboard "${dashboard.name}" (dashboard ID ${dashboard.id}).`)
    }
    return lines.join('\n')
}

export function useHomeModelContext(app: App | null, text: string): void {
    useEffect(() => {
        if (!app?.getHostCapabilities()?.updateModelContext) {
            return
        }
        void app.updateModelContext({ content: [{ type: 'text', text }] }).catch(() => undefined)
    }, [app, text])
}
