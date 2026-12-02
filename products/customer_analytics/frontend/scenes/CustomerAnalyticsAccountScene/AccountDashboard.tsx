import './AccountDashboard.scss'

import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { Empty, EmptyDescription, EmptyHeader, EmptyTitle, Skeleton } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { DashboardActions } from 'products/dashboards_v2/frontend/dashboard/actions/DashboardActions'
import { DashboardView } from 'products/dashboards_v2/frontend/dashboard/core/DashboardView'
import { runSampleQuery } from 'products/dashboards_v2/frontend/fixtures/runSampleQuery'
import { createChartPanel } from 'products/dashboards_v2/frontend/panels/chart/createChartPanel'
import { markdownPanel } from 'products/dashboards_v2/frontend/panels/markdown/markdownSpec'
import { createQueryBatchRunner } from 'products/dashboards_v2/frontend/query/queryBatchRunner'

import { AccountViewTemplateDialog } from '../CustomerAnalyticsConfigurationScene/account/AccountViewTemplateDialog'
import { bindAccountToRunQuery } from './accountDashboardQuery'
import { accountDashboardViewLogic } from './accountDashboardViewLogic'
import { AccountViewDeleteDialog } from './AccountViewDeleteDialog'
import { AccountViewName } from './AccountViewName'
import { AccountViewStopSyncDialog } from './AccountViewStopSyncDialog'
import { AccountViewSyncDialog } from './AccountViewSyncDialog'
import { customerAnalyticsAccountSceneLogic } from './customerAnalyticsAccountSceneLogic'
import { useAccountViewMenuActions } from './useAccountViewMenuActions'

const SAMPLE_PANELS = [createChartPanel({ runQuery: runSampleQuery }), markdownPanel]

interface AccountDashboardProps {
    projectId: number
    viewId: string
}

export function AccountDashboard({ projectId, viewId }: AccountDashboardProps): JSX.Element {
    const logic = accountDashboardViewLogic({ projectId, viewId })
    const { dashboard, loaded, activeTabId, disabledReasonFor, canUndo, canRedo } = useValues(logic)
    const { applyDashboardEdit, setActiveTab, undo, redo } = useActions(logic)
    const { featureFlags } = useValues(featureFlagLogic)
    const { currentTeamId } = useValues(teamLogic)
    const { account } = useValues(customerAnalyticsAccountSceneLogic)
    const externalId = account?.external_id ?? ''
    const accountId = account?.id ?? ''
    const dashboardActions = useAccountViewMenuActions({ projectId, viewId, accountId })
    // The query batch endpoint only answers for projects and people with both dashboards v2 flags.
    const runsRealQueries =
        !!featureFlags[FEATURE_FLAGS.DASHBOARD_V2] && !!featureFlags[FEATURE_FLAGS.DASHBOARD_V2_USERS]
    const panels = useMemo(
        () =>
            runsRealQueries && currentTeamId
                ? [
                      createChartPanel({
                          runQuery: bindAccountToRunQuery(createQueryBatchRunner(currentTeamId), externalId),
                      }),
                      markdownPanel,
                  ]
                : SAMPLE_PANELS,
        [runsRealQueries, currentTeamId, externalId]
    )

    if (!loaded) {
        return <Skeleton className="m-4 h-64" />
    }

    if (!dashboard) {
        return (
            <Empty>
                <EmptyHeader>
                    <EmptyTitle>Couldn't open this view</EmptyTitle>
                    <EmptyDescription>
                        Refresh the page. If it still doesn't open, a newer version of PostHog may have saved it.
                    </EmptyDescription>
                </EmptyHeader>
            </Empty>
        )
    }

    return (
        <>
            <DashboardView
                surface="customer-analytics-account"
                dashboard={dashboard}
                activeTabId={activeTabId}
                panels={panels}
                disabledReasonFor={disabledReasonFor}
                onEdit={applyDashboardEdit}
                onActiveTabChange={setActiveTab}
                history={{ canUndo, canRedo, onUndo: undo, onRedo: redo }}
                refresh={{}}
                dashboardActions={dashboardActions}
                header={
                    <header className="flex flex-wrap items-center justify-between gap-2">
                        <AccountViewName projectId={projectId} viewId={viewId} />
                        <DashboardActions />
                    </header>
                }
            />
            <AccountViewDeleteDialog projectId={projectId} viewId={viewId} accountId={accountId} />
            <AccountViewStopSyncDialog projectId={projectId} viewId={viewId} />
            <AccountViewSyncDialog projectId={projectId} viewId={viewId} />
            <AccountViewTemplateDialog projectId={projectId} />
        </>
    )
}
