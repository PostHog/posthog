import { useValues } from 'kea'
import { type ReactNode, useMemo } from 'react'

import { ChartThemeProvider } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { sampleDataStateLogic } from 'scenes/insights/EmptyStates/sampleDataStateLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { teamLogic } from 'scenes/teamLogic'

import { DashboardView } from 'products/dashboards_v2/frontend/dashboard/core/DashboardView'
import { dashboardFromJson } from 'products/dashboards_v2/frontend/dashboard/document/dashboardFromJson'
import { analyticsFilterKinds } from 'products/dashboards_v2/frontend/filters/analytics/analyticsFilterKinds'
import { useFiltersController } from 'products/dashboards_v2/frontend/filters/useFiltersController'
import { createChartPanel } from 'products/dashboards_v2/frontend/panels/chart/createChartPanel'
import { createQueryBatchRunner } from 'products/dashboards_v2/frontend/query/queryBatchRunner'

import { getHomeTabDashboardV2 } from './homeTabDashboardV2'

const HOME_DASHBOARD = getHomeTabDashboardV2()

export function HomeTabDefaultV2({ dashboardActions }: { dashboardActions?: ReactNode }): JSX.Element | null {
    const chartTheme = useChartTheme()
    const { currentTeamId, timezone } = useValues(teamLogic)
    const { currentOrganization } = useValues(organizationLogic)
    const { shouldShowSampleData } = useValues(sampleDataStateLogic)

    const panels = useMemo(() => {
        const teams = currentOrganization?.teams ?? []
        const runQuery = currentTeamId
            ? createQueryBatchRunner(currentTeamId, {
                  allowsProject: (project) => teams.some((team) => team.id === project || team.project_id === project),
              })
            : undefined
        return [createChartPanel({ runQuery, sampleData: shouldShowSampleData })]
    }, [currentTeamId, currentOrganization, shouldShowSampleData])
    const filterKinds = useMemo(() => analyticsFilterKinds({ timezone }), [timezone])
    const filters = useFiltersController(filterKinds)
    const { dashboard } = useMemo(() => dashboardFromJson(HOME_DASHBOARD, panels, filterKinds), [panels, filterKinds])

    if (!dashboard) {
        return null
    }

    return (
        <ChartThemeProvider value={chartTheme}>
            <DashboardView
                surface="product-analytics-home"
                timezone={timezone}
                dashboard={dashboard}
                panels={panels}
                filters={filters}
                refresh={{}}
                header={
                    <div className="flex items-center justify-between gap-2">
                        <h2 className="m-0 min-w-0 text-lg font-semibold">Product Analytics Overview</h2>
                        {/* The page header shows these on wide screens, as on the v1 Home. */}
                        <div className="shrink-0 whitespace-nowrap @min-[48rem]/saved-insights:hidden">
                            {dashboardActions}
                        </div>
                    </div>
                }
            />
        </ChartThemeProvider>
    )
}
