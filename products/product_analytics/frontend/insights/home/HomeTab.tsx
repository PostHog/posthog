import { useValues } from 'kea'
import posthog from 'posthog-js'
import type { ReactNode } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { LemonSkeleton } from 'lib/lemon-ui/LemonSkeleton'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { newDashboardLogic } from 'scenes/dashboard/newDashboardLogic'
import { teamLogic } from 'scenes/teamLogic'

import { HomeTabDashboard, HomeTabPage } from './HomeTabDashboard'
import { HomeTabDefault } from './HomeTabDefault'
import { HomeTabDefaultV2 } from './HomeTabDefaultV2'

export function HomeTab({
    dashboardActions,
    page,
}: {
    dashboardActions?: ReactNode
    /** Set when Home is the whole page: a custom dashboard then shows as the full, editable dashboard. */
    page?: HomeTabPage
}): JSX.Element {
    const { currentTeam, currentTeamLoading } = useValues(teamLogic)
    const { isLoading: dashboardCreationLoading } = useValues(newDashboardLogic)
    const { featureFlags } = useValues(featureFlagLogic)

    useOnMountEffect(() => {
        posthog.capture('product analytics home viewed')
    })

    if (!currentTeam && currentTeamLoading) {
        return (
            <>
                {page?.title}
                <div className="flex min-h-80 flex-col gap-3 py-3" aria-label="Loading product analytics Home">
                    <LemonSkeleton.Row repeat={3} />
                </div>
            </>
        )
    }

    if (currentTeam?.home_tab_dashboard && !dashboardCreationLoading) {
        return (
            <div className="@container/home-tab pb-4 @min-[48rem]/saved-insights:py-3">
                <HomeTabDashboard
                    dashboardId={currentTeam.home_tab_dashboard}
                    dashboardActions={dashboardActions}
                    page={page}
                />
            </div>
        )
    }

    return (
        <>
            {page?.title}
            <div className="@container/home-tab pb-4 @min-[48rem]/saved-insights:py-3">
                {dashboardCreationLoading ? (
                    <div
                        className="flex min-h-80 flex-col gap-3 py-3"
                        role="status"
                        aria-live="polite"
                        aria-label="Creating your dashboard"
                    >
                        <div className="font-semibold">Creating your dashboard…</div>
                        <LemonSkeleton.Row repeat={3} />
                    </div>
                ) : featureFlags[FEATURE_FLAGS.PRODUCT_ANALYTICS_HOME_TAB_DASHBOARD_V2] ? (
                    <HomeTabDefaultV2 dashboardActions={dashboardActions} />
                ) : (
                    <HomeTabDefault dashboardActions={dashboardActions} />
                )}
            </div>
        </>
    )
}
