import { useActions, useValues } from 'kea'

import * as chartPng from '@posthog/brand/hoggies/png/chart'
import { IconPlus, IconSparkles } from '@posthog/icons'

import { pngHoggie } from 'lib/brand/hoggies'
import { AccessControlAction } from 'lib/components/AccessControlAction'
import { ProductIntroduction } from 'lib/components/ProductIntroduction/ProductIntroduction'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import {
    reportDashboardEmptyAddChartClicked,
    reportDashboardEmptyStartWithAiClicked,
} from 'scenes/dashboard/dashboardEvents'
import { DASHBOARD_CANNOT_EDIT_MESSAGE } from 'scenes/dashboard/DashboardHeader'
import { dashboardLogic } from 'scenes/dashboard/dashboardLogic'
import { maxGlobalLogic } from 'scenes/max/maxGlobalLogic'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { AccessControlLevel, AccessControlResourceType, DashboardType, SidePanelTab } from '~/types'

import { addInsightToDashboardLogic } from './addInsightToDashboardModalLogic'
import { DashboardLoadingState } from './components/DashboardLoadingState/DashboardLoadingState'

const HedgehogChart = pngHoggie(chartPng)

function DashboardEmptyActions({
    canEdit,
    dashboard,
    aiDisabledReason,
    onAddInsight,
    onStartWithAi,
}: {
    canEdit: boolean
    dashboard: DashboardType | null | undefined
    aiDisabledReason: string | false
    onAddInsight: () => void
    onStartWithAi: () => void
}): JSX.Element | null {
    if (!dashboard) {
        return null
    }

    return (
        <div className="flex flex-wrap items-center justify-center gap-2 @min-[48rem]/main-content:justify-start">
            <AccessControlAction
                resourceType={AccessControlResourceType.Dashboard}
                minAccessLevel={AccessControlLevel.Editor}
                userAccessLevel={dashboard.user_access_level}
            >
                <LemonButton
                    data-attr="dashboard-add-graph-header"
                    type="primary"
                    icon={<IconPlus />}
                    onClick={() => {
                        reportDashboardEmptyAddChartClicked(dashboard.id)
                        onAddInsight()
                    }}
                    disabledReason={canEdit ? null : DASHBOARD_CANNOT_EDIT_MESSAGE}
                >
                    Add a chart
                </LemonButton>
            </AccessControlAction>
            {!aiDisabledReason && (
                <AccessControlAction
                    resourceType={AccessControlResourceType.Dashboard}
                    minAccessLevel={AccessControlLevel.Editor}
                    userAccessLevel={dashboard.user_access_level}
                >
                    <LemonButton
                        data-attr="dashboard-start-with-ai"
                        type="secondary"
                        icon={<IconSparkles />}
                        onClick={() => {
                            reportDashboardEmptyStartWithAiClicked(dashboard.id)
                            onStartWithAi()
                        }}
                        disabledReason={canEdit ? null : DASHBOARD_CANNOT_EDIT_MESSAGE}
                    >
                        Start with a prompt
                    </LemonButton>
                </AccessControlAction>
            )}
        </div>
    )
}

function EmptyDashboardContent({ canEdit }: { canEdit: boolean }): JSX.Element {
    const { showAddInsightToDashboardModal } = useActions(addInsightToDashboardLogic)
    const { dashboard } = useValues(dashboardLogic)
    const { openSidePanel } = useActions(sidePanelStateLogic)
    const { dataProcessingAccepted, dataProcessingApprovalDisabledReason } = useValues(maxGlobalLogic)
    const aiDisabledReason =
        !dataProcessingAccepted &&
        (dataProcessingApprovalDisabledReason ?? 'Approve AI data processing to use PostHog AI')

    return (
        <ProductIntroduction
            thingName="insight"
            titleOverride="Every great dashboard starts with one tile"
            description={canEdit ? '' : 'Tiles show up here once someone adds them.'}
            isEmpty={true}
            customHog={HedgehogChart}
            hogLayout="responsive"
            useMainContentContainerQueries={true}
            className="mt-2 mb-2 py-4 @min-[48rem]/main-content:py-14"
            contentClassName="[&>div:last-child]:!mt-4"
            actionElementOverride={
                <DashboardEmptyActions
                    canEdit={canEdit}
                    dashboard={dashboard}
                    aiDisabledReason={aiDisabledReason}
                    onAddInsight={showAddInsightToDashboardModal}
                    onStartWithAi={() => openSidePanel(SidePanelTab.Max)}
                />
            }
        />
    )
}

export function EmptyDashboardComponent({ loading, canEdit }: { loading: boolean; canEdit: boolean }): JSX.Element {
    if (loading) {
        return <DashboardLoadingState />
    }

    return <EmptyDashboardContent canEdit={canEdit} />
}
