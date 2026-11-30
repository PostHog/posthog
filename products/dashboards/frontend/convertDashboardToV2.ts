import { useValues } from 'kea'

import { ApiError } from 'lib/api-error'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { accessLevelSatisfied } from 'lib/utils/accessControlUtils'
import { getCurrentTeamId } from 'lib/utils/getAppContext'
import { addProjectIdIfMissing } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { AccessControlLevel, AccessControlResourceType, DashboardType } from '~/types'

import { dashboardV2BoardsFromDashboardCreate } from './generated/api'

export function useCanConvertToV2(dashboard: Pick<DashboardType, 'user_access_level'> | null): boolean {
    const { user } = useValues(userLogic)
    const hasDashboardV2 = useFeatureFlag('DASHBOARD_V2')
    const hasDashboardV2Users = useFeatureFlag('DASHBOARD_V2_USERS')
    // TODO(2026-12-31): drop the staff check once converting opens to everyone on the dashboard-v2 flags.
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

export async function convertDashboardToV2(dashboardId: number): Promise<void> {
    // Opened during the click, because a browser blocks a tab opened after the request returns.
    const tab = window.open('', '_blank')
    try {
        const { board, skipped_tiles } = await dashboardV2BoardsFromDashboardCreate(String(getCurrentTeamId()), {
            dashboard_id: dashboardId,
        })
        lemonToast.success(convertedMessage(skipped_tiles))
        if (tab) {
            tab.opener = null
            tab.location.href = addProjectIdIfMissing(urls.dashboardV2(board.uid))
        }
    } catch (error) {
        tab?.close()
        lemonToast.error(
            (error instanceof ApiError && error.detail) ||
                "Couldn't convert this dashboard. Try again, and if it keeps happening contact support."
        )
    }
}

function convertedMessage(skippedTiles: number): string {
    if (skippedTiles === 0) {
        return 'Converted to a v2 dashboard.'
    }
    const tiles = skippedTiles === 1 ? '1 tile was' : `${skippedTiles} tiles were`
    return `Converted to a v2 dashboard. ${tiles} left out because you can't view those insights.`
}
