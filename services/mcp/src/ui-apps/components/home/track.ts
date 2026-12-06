import { capture } from '../../analytics/posthog'
import type { HomeAction, HomeData } from '../../apps/home-data'

export type HomeTrack = (event: string, properties?: Record<string, unknown>) => void

export function homeTracker(data: Pick<HomeData, 'project_id' | 'analytics_groups'>): HomeTrack {
    return (event, properties = {}) =>
        capture(event, { ...properties, project_id: String(data.project_id), $groups: data.analytics_groups })
}

export function trackAction(track: HomeTrack, action: HomeAction, properties: Record<string, unknown> = {}): void {
    track('mcp_ui_app_home_action_clicked', { ...properties, action })
}
