import { useValues } from 'kea'
import { router } from 'kea-router'

import { ApiConfig } from 'lib/api'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { accessLevelSatisfied } from 'lib/utils/accessControlUtils'
import { addProjectIdIfMissing } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { listAllInsightVariables } from '~/queries/nodes/DataVisualization/Components/Variables/variableDataLogic'
import { AccessControlLevel, AccessControlResourceType, type DashboardType } from '~/types'

import { dashboardsRetrieve } from 'products/dashboards/frontend/generated/api'

export function useCanConvertToV2(dashboard: Pick<DashboardType, 'user_access_level'> | null): boolean {
    const { user } = useValues(userLogic)
    const hasDashboardV2 = useFeatureFlag('DASHBOARD_V2')
    const hasDashboardV2Users = useFeatureFlag('DASHBOARD_V2_USERS')
    // TODO(2026-12-03): once #143092 adds per-board access rules, copy the source dashboard's rules to the new board.
    // Until then a converted board falls back to project-level access.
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

// Both menus offer the action, so a second click while the first converts would create a second board.
let converting = false

export async function convertDashboardToV2(dashboard: DashboardType): Promise<void> {
    if (converting) {
        return
    }
    converting = true
    // Opened during the click, because a browser blocks a tab opened after the request returns.
    const tab = window.open('', '_blank')
    try {
        // Loaded on click, so the v1 dashboard scene doesn't carry the board code.
        const [{ importPostHog }, { checkedImport }, { createBoard }, { plural, tileCounts }, querySchema] =
            await Promise.all([
                import('products/dashboards_v2/frontend/import/posthog/posthogImport'),
                import('products/dashboards_v2/frontend/import/service/importDashboard'),
                import('products/dashboards_v2/frontend/dashboard/saved/createBoard'),
                import('products/dashboards_v2/frontend/import/core/importReport'),
                import('~/queries/schema.json'),
            ])
        // Refetched, because the scene's copy carries any `query_variables` overrides from its URL, which would
        // become the board's shared defaults.
        const [saved, variables] = await Promise.all([
            dashboardsRetrieve(String(ApiConfig.getCurrentProjectId()), dashboard.id),
            listAllInsightVariables(),
        ])
        const result = checkedImport(importPostHog(saved, variables, querySchema.definitions))
        if ('error' in result) {
            tab?.close()
            lemonToast.error(result.error)
            return
        }
        const uid = await createBoard(result.dashboard)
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
            tab.location.href = addProjectIdIfMissing(urls.dashboardV2(uid))
        } else {
            router.actions.push(urls.dashboardV2(uid))
        }
    } catch {
        tab?.close()
        lemonToast.error("Couldn't convert this dashboard. Try again, and if it keeps happening contact support.")
    } finally {
        converting = false
    }
}
