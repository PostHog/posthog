import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconCode2, IconCopy, IconNotebook, IconRocket, IconPalette, IconTrash } from '@posthog/icons'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { SceneExportDropdownMenu } from 'lib/components/Scenes/InsightOrDashboard/SceneExportDropdownMenu'
import { SceneDuplicate } from 'lib/components/Scenes/SceneDuplicate'
import { SceneFile } from 'lib/components/Scenes/SceneFile'
import { SceneFullscreen } from 'lib/components/Scenes/SceneFullscreen'
import { SceneMetalyticsSummaryButton } from 'lib/components/Scenes/SceneMetalyticsSummaryButton'
import { SceneTags } from 'lib/components/Scenes/SceneTags'
import { SceneActivityIndicator } from 'lib/components/Scenes/SceneUpdateActivityInfo'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { ButtonPrimitive } from 'lib/ui/Button/ButtonPrimitives'
import { DashboardEventSource } from 'lib/utils/eventUsageLogic'
import { slugify } from 'lib/utils/strings'
import { dashboardLogic } from 'scenes/dashboard/dashboardLogic'
import { dashboardTemplateForExport } from 'scenes/dashboard/dashboardUtils'
import { interProjectCopyLogic } from 'scenes/resource-transfer/interProjectCopyLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import {
    ScenePanel,
    ScenePanelActionsSection,
    ScenePanelDivider,
    ScenePanelInfoSection,
} from '~/layout/scenes/SceneLayout'
import { notebooksModel } from '~/models/notebooksModel'
import { AccessControlLevel, AccessControlResourceType, DashboardMode, ExporterFormat } from '~/types'

import { convertDashboardToV2, useCanConvertToV2 } from './convertDashboardToV2'
import { dashboardInsightColorsModalLogic } from './dashboardInsightColorsModalLogic'
import { DashboardTemplateModal } from './dashboards/templates/DashboardTemplateModal'
import { DashboardSaveAsTemplateSceneActions } from './DashboardSaveAsTemplateSceneActions'
import { deleteDashboardLogic } from './deleteDashboardLogic'
import { duplicateDashboardLogic } from './duplicateDashboardLogic'

const RESOURCE_TYPE = 'dashboard'

export function DashboardScenePanel(): JSX.Element | null {
    const {
        dashboard,
        dashboardMode,
        canEditDashboard,
        isSavingTags,
        asDashboardTemplate,
        currentDashboardVariables,
        effectiveRefreshFilters,
        apiUrl,
        tiles,
    } = useValues(dashboardLogic)
    const { setDashboardMode, updateDashboardTags, setTerraformModalOpen } = useActions(dashboardLogic)
    const { createNotebookFromDashboard } = useActions(notebooksModel)
    const { showInsightColorsModal } = useActions(dashboardInsightColorsModalLogic)
    const { showDuplicateDashboardModal } = useActions(duplicateDashboardLogic)
    const { showDeleteDashboardModal } = useActions(deleteDashboardLogic)

    const { user } = useValues(userLogic)
    const { canCopyToProject } = useValues(interProjectCopyLogic)
    const hasDashboardColors = useFeatureFlag('PRODUCT_ANALYTICS_DASHBOARD_COLORS')
    const canConvertToV2 = useCanConvertToV2(dashboard)

    const { push } = useActions(router)

    return (
        <ScenePanel>
            <ScenePanelInfoSection>
                <SceneTags
                    onSave={(tags) => updateDashboardTags(tags)}
                    canEdit={canEditDashboard}
                    tags={dashboard?.tags}
                    dataAttrKey={RESOURCE_TYPE}
                    loading={isSavingTags}
                />
                <SceneFile dataAttrKey={RESOURCE_TYPE} />
                <SceneActivityIndicator at={dashboard?.created_at} by={dashboard?.created_by} prefix="Created" />
            </ScenePanelInfoSection>
            <ScenePanelDivider />

            <ScenePanelActionsSection>
                {dashboard && (
                    <>
                        <SceneDuplicate
                            dataAttrKey={RESOURCE_TYPE}
                            onClick={() => showDuplicateDashboardModal(dashboard.id, dashboard.name)}
                        />
                        {canConvertToV2 && (
                            <ButtonPrimitive
                                menuItem
                                onClick={() => void convertDashboardToV2(dashboard)}
                                data-attr="dashboard-convert-to-v2"
                            >
                                <IconRocket />
                                Convert to v2
                            </ButtonPrimitive>
                        )}
                        {canCopyToProject && (
                            <ButtonPrimitive
                                menuItem
                                onClick={() => push(urls.resourceTransfer('Dashboard', dashboard.id))}
                                data-attr="dashboard-copy-to-project"
                                tooltip="Copy this dashboard to another project"
                            >
                                <IconCopy />
                                Copy to another project
                            </ButtonPrimitive>
                        )}
                        <SceneFullscreen
                            dataAttrKey={RESOURCE_TYPE}
                            onClick={() => {
                                if (dashboardMode === DashboardMode.Fullscreen) {
                                    setDashboardMode(null, DashboardEventSource.SceneCommonButtons)
                                } else {
                                    setDashboardMode(DashboardMode.Fullscreen, DashboardEventSource.SceneCommonButtons)
                                }
                            }}
                            isFullscreen={dashboardMode === DashboardMode.Fullscreen}
                        />
                    </>
                )}

                {dashboard && canEditDashboard && (
                    <>
                        {hasDashboardColors && tiles.length > 0 && (
                            <ButtonPrimitive
                                onClick={() => showInsightColorsModal(dashboard.id)}
                                menuItem
                                data-attr={`${RESOURCE_TYPE}-customize-colors`}
                            >
                                <IconPalette />
                                Customize colors
                            </ButtonPrimitive>
                        )}
                        <ButtonPrimitive
                            onClick={() => createNotebookFromDashboard(dashboard)}
                            menuItem
                            data-attr={`${RESOURCE_TYPE}-create-notebook-from-dashboard`}
                        >
                            <IconNotebook />
                            Create notebook from dashboard
                        </ButtonPrimitive>
                        <SceneExportDropdownMenu
                            dropdownMenuItems={[
                                ...[
                                    { format: ExporterFormat.PNG, extension: 'png' },
                                    { format: ExporterFormat.PDF, extension: 'pdf' },
                                ].map(({ format, extension }) => ({
                                    format,
                                    dashboard: dashboard.id,
                                    context: {
                                        path: apiUrl(),
                                        variables_override: currentDashboardVariables,
                                        filters_override: effectiveRefreshFilters,
                                    },
                                    dataAttr: `${RESOURCE_TYPE}-export-${extension}`,
                                })),
                                ...(user?.is_staff
                                    ? [
                                          {
                                              format: ExporterFormat.JSON,
                                              context: {
                                                  localData: JSON.stringify(
                                                      dashboardTemplateForExport(asDashboardTemplate)
                                                  ),
                                                  filename: `dashboard-${slugify(dashboard?.name || 'nameless dashboard')}.json`,
                                                  mediaType: ExporterFormat.JSON,
                                              },
                                              dataAttr: `${RESOURCE_TYPE}-export-json`,
                                          },
                                      ]
                                    : []),
                            ]}
                        />
                    </>
                )}

                {dashboard && (
                    <ButtonPrimitive
                        onClick={() => setTerraformModalOpen(true)}
                        menuItem
                        data-attr={`${RESOURCE_TYPE}-manage-terraform`}
                    >
                        <IconCode2 />
                        Manage with Terraform
                    </ButtonPrimitive>
                )}

                <DashboardSaveAsTemplateSceneActions />

                {dashboard && <SceneMetalyticsSummaryButton dataAttrKey={RESOURCE_TYPE} />}
            </ScenePanelActionsSection>
            {dashboard && canEditDashboard && (
                <>
                    <ScenePanelDivider />
                    <ScenePanelActionsSection>
                        <AccessControlAction
                            resourceType={AccessControlResourceType.Dashboard}
                            minAccessLevel={AccessControlLevel.Editor}
                            userAccessLevel={dashboard.user_access_level}
                        >
                            {({ disabledReason }) => (
                                <ButtonPrimitive
                                    menuItem
                                    variant="danger"
                                    disabled={!!disabledReason}
                                    {...(disabledReason && { tooltip: disabledReason })}
                                    onClick={() => showDeleteDashboardModal(dashboard.id)}
                                >
                                    <IconTrash />
                                    Delete dashboard
                                </ButtonPrimitive>
                            )}
                        </AccessControlAction>
                    </ScenePanelActionsSection>
                </>
            )}
            <DashboardTemplateModal />
        </ScenePanel>
    )
}
