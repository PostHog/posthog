import { useActions, useValues } from 'kea'

import * as ideaPng from '@posthog/brand/hoggies/png/idea'
import { IconPlus, IconSparkles } from '@posthog/icons'
import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@posthog/quill'

import { pngHoggie } from 'lib/brand/hoggies'
import { AccessControlAction } from 'lib/components/AccessControlAction'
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

const HedgehogIdea = pngHoggie(ideaPng)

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
        <div className="flex flex-wrap items-center justify-center gap-2">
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
        <Empty className="border-none py-16" data-attr="dashboard-empty-state">
            <EmptyHeader>
                <EmptyMedia>
                    <HedgehogIdea size="8rem" />
                </EmptyMedia>
                <EmptyTitle>Every great dashboard starts with one tile</EmptyTitle>
                {!canEdit && <EmptyDescription>Tiles show up here once someone adds them.</EmptyDescription>}
            </EmptyHeader>
            <EmptyContent>
                <DashboardEmptyActions
                    canEdit={canEdit}
                    dashboard={dashboard}
                    aiDisabledReason={aiDisabledReason}
                    onAddInsight={showAddInsightToDashboardModal}
                    onStartWithAi={() => openSidePanel(SidePanelTab.Max)}
                />
            </EmptyContent>
        </Empty>
    )
}

export function EmptyDashboardComponent({ loading, canEdit }: { loading: boolean; canEdit: boolean }): JSX.Element {
    if (loading) {
        return <DashboardLoadingState />
    }

    return <EmptyDashboardContent canEdit={canEdit} />
}
