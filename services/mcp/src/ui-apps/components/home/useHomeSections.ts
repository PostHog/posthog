import type { App } from '@modelcontextprotocol/ext-apps'

import type { HomeBriefingDays } from '../../apps/home-data'
import { type LatestEvents, useLatestEvents } from './activity/useLatestEvents'
import { type BriefingLoad, useBriefing } from './briefing/useBriefing'
import { type HomeDashboardState, useHomeDashboard } from './dashboard/useHomeDashboard'

export interface HomeSections {
    briefing: BriefingLoad
    feed: LatestEvents
    dashboard: HomeDashboardState
}

export function useHomeSections(
    app: App | null,
    projectId: number,
    days: HomeBriefingDays,
    enabled: boolean
): HomeSections {
    const briefing = useBriefing(app, projectId, days, enabled)
    const dashboard = useHomeDashboard(enabled ? app : null, projectId)
    const feed = useLatestEvents(app, projectId, {
        enabled,
        listening: false,
        onRevisionChange: () => {
            briefing.retry()
            dashboard.retry()
        },
    })
    return { briefing, feed, dashboard }
}
