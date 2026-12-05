import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconChevronDown } from '@posthog/icons'
import { LemonButton, LemonModal } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { Shortcut } from 'lib/components/Shortcuts/Shortcut'
import { keyBinds } from 'lib/components/Shortcuts/shortcuts'
import { FEATURE_FLAGS } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonTab, LemonTabs } from 'lib/lemon-ui/LemonTabs'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { DashboardsTab, dashboardsLogic } from 'scenes/dashboard/dashboards/dashboardsLogic'
import { newDashboardLogic } from 'scenes/dashboard/newDashboardLogic'
import { NewDashboardModal } from 'scenes/dashboard/NewDashboardModal'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene, SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { CrossProjectDashboardsList } from 'products/cross_project_dashboards/frontend/CrossProjectDashboardsList'
import { NewCrossProjectDashboardButton } from 'products/cross_project_dashboards/frontend/NewCrossProjectDashboardButton'
import { dashboardsEmptyState } from 'products/dashboards/frontend/emptyState/dashboardsEmptyState'

import { DashboardTemplateEditor } from '../DashboardTemplateEditor'
import { DeleteDashboardModal } from '../DeleteDashboardModal'
import { DuplicateDashboardModal } from '../DuplicateDashboardModal'
import { DashboardsSceneMenuBar } from './DashboardsSceneMenuBar'
import { DashboardsTableContainer } from './DashboardsTable'
import { NewDashboardMenu } from './NewDashboardMenu'
import { QuillDashboardsActions } from './QuillDashboardsActions'
import { DashboardTemplateModal } from './templates/DashboardTemplateModal'
import { DashboardTemplatesTable } from './templates/DashboardTemplatesTable'

export const scene: SceneExport = {
    component: Dashboards,
    logic: dashboardsLogic,
    productKey: ProductKey.PRODUCT_ANALYTICS,
    emptyState: dashboardsEmptyState,
}

export function Dashboards(): JSX.Element {
    const { searchParams } = useValues(router)
    const { setCurrentTab } = useActions(dashboardsLogic)
    const { currentTab } = useValues(dashboardsLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const crossProjectEnabled = !!featureFlags[FEATURE_FLAGS.CROSS_PROJECT_DASHBOARDS]
    const crossProjectTabOpen = crossProjectEnabled && currentTab === DashboardsTab.CrossProject
    const templatesModalOpen = String(searchParams.templates) === '1'
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const dashboardsV2Enabled =
        !!featureFlags[FEATURE_FLAGS.DASHBOARD_V2] && !!featureFlags[FEATURE_FLAGS.DASHBOARD_V2_USERS]
    const enabledTabs: LemonTab<DashboardsTab>[] = [
        {
            key: DashboardsTab.All,
            label: 'All dashboards',
        },
        { key: DashboardsTab.Yours, label: 'My dashboards' },
        ...(crossProjectEnabled ? [{ key: DashboardsTab.CrossProject, label: 'Cross-project dashboards' }] : []),
    ]

    return (
        <SceneContent>
            <NewDashboardModal />
            <DuplicateDashboardModal />
            <DeleteDashboardModal />
            <LemonModal
                title="Manage templates"
                isOpen={templatesModalOpen}
                onClose={() =>
                    router.actions.push(urls.dashboards(), {
                        ...searchParams,
                        templates: undefined,
                        templateFilter: undefined,
                    })
                }
                width="min(1200px, calc(100vw - 3rem))"
                data-attr="dashboard-templates-modal"
            >
                {templatesModalOpen && <DashboardTemplatesTable />}
            </LemonModal>
            <DashboardTemplateEditor />
            <DashboardTemplateModal />

            <DashboardsSceneMenuBar />
            <SceneTitleSection
                name={sceneConfigurations[Scene.Dashboards].name}
                description={sceneConfigurations[Scene.Dashboards].description}
                resourceType={{
                    type: sceneConfigurations[Scene.Dashboards].iconType || 'default_icon_type',
                }}
                actions={
                    <div className="flex items-center gap-2">
                        {dashboardsV2Enabled && (
                            <Button
                                variant="outline"
                                data-attr="dashboards-v2-link"
                                render={<LinkPrimitive to={urls.dashboardsV2()} />}
                            >
                                Dashboards v2
                            </Button>
                        )}
                        <NewDashboardActions crossProjectTabOpen={crossProjectTabOpen} todayRailNav={todayRailNav} />
                    </div>
                }
            />
            <LemonTabs
                onChange={(newKey) => {
                    setCurrentTab(newKey)
                }}
                activeKey={currentTab}
                tabs={enabledTabs}
                sceneInset
            />

            {crossProjectTabOpen ? <CrossProjectDashboardsList /> : <DashboardsTableContainer />}
        </SceneContent>
    )
}

function NewDashboardActions({
    crossProjectTabOpen,
    todayRailNav,
}: {
    crossProjectTabOpen: boolean
    todayRailNav: boolean
}): JSX.Element {
    const { showNewDashboardModal } = useActions(newDashboardLogic)
    if (crossProjectTabOpen) {
        return <NewCrossProjectDashboardButton />
    }
    if (todayRailNav) {
        return <QuillDashboardsActions />
    }
    return (
        <AccessControlAction
            resourceType={AccessControlResourceType.Dashboard}
            minAccessLevel={AccessControlLevel.Editor}
        >
            <Shortcut
                name="NewDashboard"
                keybind={[keyBinds.new]}
                intent="New dashboard"
                interaction="click"
                scope={Scene.Dashboards}
            >
                <LemonButton
                    size="small"
                    data-attr="new-dashboard"
                    onClick={showNewDashboardModal}
                    type="primary"
                    sideAction={{
                        icon: <IconChevronDown />,
                        'aria-label': 'More dashboard options',
                        'data-attr': 'new-dashboard-dropdown',
                        dropdown: {
                            placement: 'bottom-end',
                            overlay: <NewDashboardMenu />,
                        },
                    }}
                >
                    New dashboard
                </LemonButton>
            </Shortcut>
        </AccessControlAction>
    )
}
