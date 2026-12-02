import { useValues } from 'kea'

import { ApiConfig } from 'lib/api'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { accessLevelSatisfied } from 'lib/utils/accessControlUtils'
import { addProjectIdIfMissing } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { AccessControlLevel, AccessControlResourceType, type DashboardType } from '~/types'

import { dashboardV2BoardsCreate } from './generated/api'

export function useCanConvertToV2(dashboard: Pick<DashboardType, 'user_access_level'> | null): boolean {
    const { user } = useValues(userLogic)
    const hasDashboardV2 = useFeatureFlag('DASHBOARD_V2')
    const hasDashboardV2Users = useFeatureFlag('DASHBOARD_V2_USERS')
    // TODO(2026-12-02): drop the staff check once converting opens to everyone on the dashboard-v2 flags.
    // Staff only while the conversion is checked against real dashboards.
    return (
        !!user?.is_staff &&
        hasDashboardV2 &&
        hasDashboardV2Users &&
        !!dashboard &&
        accessLevelSatisfied(
            AccessControlResourceType.Dashboard,
            dashboard.user_access_level,
            AccessControlLevel.Manager
        )
    )
}

// The same limit the v2 scene gives board creation, so a hung request doesn't leave a blank tab open.
const BOARD_CREATION_TIMEOUT_MS = 30_000

const plural = (count: number, one: string, many: string): string => `${count} ${count === 1 ? one : many}`

export async function convertDashboardToV2(dashboard: DashboardType): Promise<void> {
    // Opened during the click, because a browser blocks a tab opened after the request returns.
    const tab = window.open('', '_blank')
    try {
        // Loaded on click, so the v1 dashboard scene doesn't carry the board code.
        const [{ importPostHog }, { checkedImport }, { saveDashboard }, { tileCounts }] = await Promise.all([
            import('products/dashboards_v2/frontend/import/posthog/posthogImport'),
            import('products/dashboards_v2/frontend/import/service/importDashboard'),
            import('products/dashboards_v2/frontend/dashboard/document/sharedPanels'),
            import('products/dashboards_v2/frontend/import/core/importReport'),
        ])
        const result = checkedImport(importPostHog(dashboard))
        if ('error' in result) {
            tab?.close()
            lemonToast.error(result.error)
            return
        }
        const { user_access_level: _, ...spec } = saveDashboard(result.dashboard)
        // Boards live on the root project, so a child environment's team id would 404.
        const board = await dashboardV2BoardsCreate(
            String(ApiConfig.getCurrentProjectId()),
            { spec },
            { signal: AbortSignal.timeout(BOARD_CREATION_TIMEOUT_MS) }
        )
        const counts = tileCounts(result.report)
        const left = [
            counts.partial > 0 ? `${plural(counts.partial, 'tile is', 'tiles are')} partly converted` : '',
            counts.unsupported > 0 ? `${plural(counts.unsupported, 'tile is', 'tiles are')} kept as notes` : '',
        ].filter(Boolean)
        lemonToast.success(
            left.length === 0
                ? 'Converted to a v2 dashboard.'
                : `Converted to a v2 dashboard. ${left.join(' and ')}. Check those tiles on the new dashboard.`
        )
        if (tab) {
            tab.opener = null
            tab.location.href = addProjectIdIfMissing(urls.dashboardV2(board.uid))
        }
    } catch {
        tab?.close()
        lemonToast.error("Couldn't convert this dashboard. Try again, and if it keeps happening contact support.")
    }
}
