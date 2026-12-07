import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'

import {
    IconBell,
    IconCode2,
    IconCopy,
    IconRocket,
    IconDownload,
    IconGraph,
    IconNotebook,
    IconPalette,
    IconPulse,
    IconScreen,
    IconShare,
    IconTrash,
    IconRedo,
    IconUndo,
} from '@posthog/icons'
import { Button } from '@posthog/quill'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { exportsLogic } from 'lib/components/ExportButton/exportsLogic'
import { metalyticsLogic } from 'lib/components/Metalytics/metalyticsLogic'
import { SceneMenuBarActivityItem } from 'lib/components/Scenes/SceneMenuBarActivityItem'
import { SceneMenuBarFileItems } from 'lib/components/Scenes/SceneMenuBarFileItems'
import { SceneMenuBarPinItem } from 'lib/components/Scenes/SceneMenuBarPinItem'
import { SceneMenuBarTagsItem } from 'lib/components/Scenes/SceneMenuBarTagsItem'
import { SceneTagsCombobox } from 'lib/components/Scenes/SceneTagsCombobox'
import { SceneTagsDialog } from 'lib/components/Scenes/SceneTagsDialog'
import { SceneActivityIndicator } from 'lib/components/Scenes/SceneUpdateActivityInfo'
import { RenderKeybind } from 'lib/components/Shortcuts/RenderKeybind'
import { keyBinds } from 'lib/components/Shortcuts/shortcuts'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason, userHasAccess } from 'lib/utils/accessControlUtils'
import { DashboardEventSource } from 'lib/utils/eventUsageLogic'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { slugify } from 'lib/utils/strings'
import { AnalyticsCollectionDialogHost } from 'scenes/analytics/AnalyticsCollectionDialogHost'
import { AnalyticsCollectionMenuBarItems } from 'scenes/analytics/AnalyticsCollectionMenuBarItems'
import { ShareToSpaceTarget } from 'scenes/analytics/analyticsShareLogic'
import { dashboardLogic } from 'scenes/dashboard/dashboardLogic'
import { dashboardTemplateForExport } from 'scenes/dashboard/dashboardUtils'
import { interProjectCopyLogic } from 'scenes/resource-transfer/interProjectCopyLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import {
    SceneMenuBar,
    SceneMenuBarCheckboxItem,
    SceneMenuBarItem,
    SceneMenuBarMenu,
    SceneMenuBarPopover,
    SceneMenuBarSeparator,
    SceneMenuBarShortcut,
    SceneMenuBarSubMenu,
} from '~/layout/scenes/components/SceneMenuBar'
import { sceneLayoutLogic } from '~/layout/scenes/sceneLayoutLogic'
import { notebooksModel } from '~/models/notebooksModel'
import { AccessControlLevel, AccessControlResourceType, DashboardMode, ExporterFormat, SidePanelTab } from '~/types'

import { urlForSubscriptions } from 'products/subscriptions/frontend/components/Subscriptions/utils'

import { convertDashboardToV2, useCanConvertToV2 } from './convertDashboardToV2'
import { DashboardAddTileSubMenu } from './DashboardAddTileSubMenu'
import { DashboardCustomizeSubMenu } from './DashboardCustomizeSubMenu'
import { dashboardInsightColorsModalLogic } from './dashboardInsightColorsModalLogic'
import { dashboardTemplateModalLogic } from './dashboards/templates/dashboardTemplateModalLogic'
import { deleteDashboardLogic } from './deleteDashboardLogic'
import { duplicateDashboardLogic } from './duplicateDashboardLogic'

const RESOURCE_TYPE = 'dashboard'

export function DashboardSceneMenuBar(): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    if (!featureFlags[FEATURE_FLAGS.SCENE_MENU_BAR]) {
        return null
    }
    return <DashboardSceneMenuBarInner />
}

function DashboardSceneMenuBarInner(): JSX.Element | null {
    const {
        dashboard,
        dashboardMode,
        canEditDashboard,
        isSavingTags,
        isPinned,
        asDashboardTemplate,
        canSaveProjectDashboardTemplate,
        effectiveEditBarFilters,
        currentDashboardVariables,
        effectiveRefreshFilters,
        tiles,
        apiUrl,
        undoLayoutDisabledReason,
        redoLayoutDisabledReason,
    } = useValues(dashboardLogic)
    const {
        setDashboardMode,
        updateDashboardTags,
        togglePinned,
        setTerraformModalOpen,
        undoLayoutChange,
        redoLayoutChange,
    } = useActions(dashboardLogic)
    const { startExport } = useActions(exportsLogic)
    const { createNotebookFromDashboard } = useActions(notebooksModel)
    const { showInsightColorsModal } = useActions(dashboardInsightColorsModalLogic)
    const { setScenePanelOpen } = useActions(sceneLayoutLogic)
    const { showDuplicateDashboardModal } = useActions(duplicateDashboardLogic)
    const { showDeleteDashboardModal } = useActions(deleteDashboardLogic)
    const { openSidePanel } = useActions(sidePanelStateLogic)
    const { instanceId: metalyticsInstanceId } = useValues(metalyticsLogic)

    const { user } = useValues(userLogic)
    const { canCopyToProject } = useValues(interProjectCopyLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const hasDashboardColors = !!featureFlags[FEATURE_FLAGS.PRODUCT_ANALYTICS_DASHBOARD_COLORS]
    const canConvertToV2 = useCanConvertToV2(dashboard)
    const showMetalytics = dashboard != null && metalyticsInstanceId != null && !!featureFlags[FEATURE_FLAGS.METALYTICS]
    const consistentHeader =
        !!featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV] && !!featureFlags[FEATURE_FLAGS.CONSISTENT_SCENE_HEADER]
    const [tagsDialogOpen, setTagsDialogOpen] = useState(false)

    const { push } = useActions(router)

    if (!dashboard) {
        return null
    }

    const canShowDelete = canEditDashboard
    // Collections exist only in the Today navigation.
    const collectionTarget: ShareToSpaceTarget | null = featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV]
        ? { type: 'dashboard', ref: String(dashboard.id), name: dashboard.name || 'Untitled dashboard' }
        : null
    // Creating an export requires editor access to the export resource.
    const sharingDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.SharingConfiguration,
        AccessControlLevel.Viewer
    )
    const exportAccessControlDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.Export,
        AccessControlLevel.Editor
    )
    const customerTemplateEditorAccess = userHasAccess(AccessControlResourceType.Dashboard, AccessControlLevel.Editor)
    const customerTemplateDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.Dashboard,
        AccessControlLevel.Editor,
        undefined,
        true
    )
    const missingTemplatePayload = !asDashboardTemplate
    const saveTemplateDisabled = !customerTemplateEditorAccess || missingTemplatePayload
    const saveTemplateTooltip = !customerTemplateEditorAccess
        ? (customerTemplateDisabledReason ?? 'You need edit access to dashboard templates to save a template.')
        : missingTemplatePayload
          ? 'Template data is not ready yet. Try again in a moment.'
          : undefined

    const openInsightsInNewTabsDisabled = tiles.length === 0 ? 'Dashboard has no insights' : undefined

    const showCreateMenu = canEditDashboard // notebook + subscribe both gated on canEdit
    const showEditMenu = true // duplicate always
    const showFileMenu = true
    const showMetadataMenu = true

    return (
        <>
            <SceneMenuBar>
                {showFileMenu && (
                    <SceneMenuBarMenu label="File" dataAttr={`${RESOURCE_TYPE}-menubar-file`}>
                        {showCreateMenu && (
                            <>
                                <SceneMenuBarSubMenu label="Create">
                                    <SceneMenuBarItem
                                        onClick={() => createNotebookFromDashboard(dashboard)}
                                        data-attr={`${RESOURCE_TYPE}-menubar-create-notebook`}
                                    >
                                        <IconNotebook />
                                        Notebook from dashboard
                                    </SceneMenuBarItem>
                                    {tiles.length > 0 && (
                                        <SceneMenuBarItem
                                            onClick={() => push(urlForSubscriptions({ dashboardId: dashboard.id }))}
                                            data-attr={`${RESOURCE_TYPE}-menubar-subscribe`}
                                        >
                                            <IconBell />
                                            Subscription
                                        </SceneMenuBarItem>
                                    )}
                                </SceneMenuBarSubMenu>
                                <SceneMenuBarSeparator />
                            </>
                        )}
                        {canEditDashboard && tiles.length > 0 && (
                            <>
                                <DashboardAddTileSubMenu />
                                <DashboardCustomizeSubMenu />
                            </>
                        )}
                        {(tiles.length > 0 || dashboard.is_shared) && (
                            <SceneMenuBarItem
                                disabled={!!sharingDisabledReason}
                                tooltip={sharingDisabledReason ?? undefined}
                                onClick={() => push(urls.dashboardSharing(dashboard.id))}
                                data-attr={`${RESOURCE_TYPE}-menubar-share`}
                            >
                                <IconShare />
                                {dashboard.is_shared ? 'Sharing settings' : 'Share or embed'}
                            </SceneMenuBarItem>
                        )}
                        {(tiles.length > 0 || dashboard.is_shared) && <SceneMenuBarSeparator />}
                        <SceneMenuBarFileItems dataAttrKey={RESOURCE_TYPE} />
                        {collectionTarget && (
                            <AnalyticsCollectionMenuBarItems target={collectionTarget} dataAttrKey={RESOURCE_TYPE} />
                        )}
                        {canCopyToProject && (
                            <SceneMenuBarItem
                                onClick={() => push(urls.resourceTransfer('Dashboard', dashboard.id))}
                                data-attr={`${RESOURCE_TYPE}-menubar-copy-to-project`}
                            >
                                <IconCopy />
                                Copy to another project
                            </SceneMenuBarItem>
                        )}
                        <SceneMenuBarItem
                            opensFloatingUi
                            onClick={() => setTerraformModalOpen(true)}
                            data-attr={`${RESOURCE_TYPE}-menubar-terraform`}
                        >
                            <IconCode2 />
                            Manage with Terraform
                        </SceneMenuBarItem>
                        <SceneMenuBarItem
                            onClick={() => {
                                tiles.forEach((tile) => {
                                    if (tile.insight?.short_id == null) {
                                        return
                                    }
                                    const url = urls.insightView(
                                        tile.insight.short_id,
                                        dashboard.id,
                                        currentDashboardVariables,
                                        effectiveEditBarFilters,
                                        tile?.filters_overrides
                                    )
                                    newInternalTab(url)
                                })
                                setScenePanelOpen(false)
                            }}
                            disabled={!!openInsightsInNewTabsDisabled}
                            data-attr={`${RESOURCE_TYPE}-menubar-open-insights`}
                        >
                            <IconGraph />
                            Open insights in new tabs
                        </SceneMenuBarItem>
                        {canEditDashboard && (
                            <SceneMenuBarSubMenu label="Export">
                                {[
                                    { format: ExporterFormat.PNG, label: 'PNG' },
                                    { format: ExporterFormat.PDF, label: 'PDF' },
                                ].map(({ format, label }) => (
                                    <SceneMenuBarItem
                                        key={format}
                                        disabled={!!exportAccessControlDisabledReason}
                                        tooltip={exportAccessControlDisabledReason ?? undefined}
                                        onClick={() =>
                                            startExport({
                                                export_format: format,
                                                dashboard: dashboard.id,
                                                export_context: {
                                                    path: apiUrl(),
                                                    variables_override: currentDashboardVariables,
                                                    filters_override: effectiveRefreshFilters,
                                                },
                                            })
                                        }
                                        data-attr={`${RESOURCE_TYPE}-menubar-export-${label.toLowerCase()}`}
                                    >
                                        <IconDownload />
                                        {label}
                                    </SceneMenuBarItem>
                                ))}
                                {user?.is_staff && (
                                    <SceneMenuBarItem
                                        onClick={() =>
                                            startExport({
                                                export_format: ExporterFormat.JSON,
                                                export_context: {
                                                    localData: JSON.stringify(
                                                        dashboardTemplateForExport(asDashboardTemplate)
                                                    ),
                                                    filename: `dashboard-${slugify(
                                                        dashboard?.name || 'nameless dashboard'
                                                    )}.json`,
                                                    mediaType: ExporterFormat.JSON,
                                                },
                                            })
                                        }
                                        data-attr={`${RESOURCE_TYPE}-menubar-export-json`}
                                    >
                                        <IconDownload />
                                        JSON (staff)
                                    </SceneMenuBarItem>
                                )}
                            </SceneMenuBarSubMenu>
                        )}
                        {canShowDelete && (
                            <>
                                <SceneMenuBarSeparator />
                                <AccessControlAction
                                    resourceType={AccessControlResourceType.Dashboard}
                                    minAccessLevel={AccessControlLevel.Editor}
                                    userAccessLevel={dashboard.user_access_level}
                                >
                                    {({ disabledReason }) => (
                                        <SceneMenuBarItem
                                            variant="destructive"
                                            disabled={!!disabledReason}
                                            onClick={() => showDeleteDashboardModal(dashboard.id)}
                                            data-attr={`${RESOURCE_TYPE}-menubar-delete`}
                                        >
                                            <IconTrash />
                                            Delete dashboard
                                        </SceneMenuBarItem>
                                    )}
                                </AccessControlAction>
                            </>
                        )}
                    </SceneMenuBarMenu>
                )}
                {showEditMenu && (
                    <SceneMenuBarMenu label="Edit" dataAttr={`${RESOURCE_TYPE}-menubar-edit`}>
                        {canEditDashboard && (
                            <>
                                <SceneMenuBarItem
                                    onClick={() => undoLayoutChange()}
                                    disabled={!!undoLayoutDisabledReason}
                                    tooltip={undoLayoutDisabledReason ?? undefined}
                                    data-attr={`${RESOURCE_TYPE}-menubar-undo-layout`}
                                >
                                    <IconUndo />
                                    Undo layout change
                                    <SceneMenuBarShortcut>
                                        <RenderKeybind keybind={[keyBinds.undo]} minimal />
                                    </SceneMenuBarShortcut>
                                </SceneMenuBarItem>
                                <SceneMenuBarItem
                                    onClick={() => redoLayoutChange()}
                                    disabled={!!redoLayoutDisabledReason}
                                    tooltip={redoLayoutDisabledReason ?? undefined}
                                    data-attr={`${RESOURCE_TYPE}-menubar-redo-layout`}
                                >
                                    <IconRedo />
                                    Redo layout change
                                    <SceneMenuBarShortcut>
                                        <RenderKeybind keybind={[keyBinds.redo]} minimal />
                                    </SceneMenuBarShortcut>
                                </SceneMenuBarItem>
                                <SceneMenuBarSeparator />
                            </>
                        )}
                        <SceneMenuBarItem
                            opensFloatingUi
                            onClick={() => showDuplicateDashboardModal(dashboard.id, dashboard.name)}
                            data-attr={`${RESOURCE_TYPE}-menubar-duplicate`}
                        >
                            <IconCopy />
                            Duplicate
                        </SceneMenuBarItem>
                        {canConvertToV2 && (
                            <SceneMenuBarItem
                                onClick={() => void convertDashboardToV2(dashboard)}
                                data-attr={`${RESOURCE_TYPE}-menubar-convert-to-v2`}
                            >
                                <IconRocket />
                                Convert to v2
                            </SceneMenuBarItem>
                        )}
                        {canEditDashboard && hasDashboardColors && tiles.length > 0 && (
                            <SceneMenuBarItem
                                opensFloatingUi
                                onClick={() => showInsightColorsModal(dashboard.id)}
                                data-attr={`${RESOURCE_TYPE}-menubar-customize-colors`}
                            >
                                <IconPalette />
                                Customize colors
                            </SceneMenuBarItem>
                        )}
                        {canSaveProjectDashboardTemplate && (
                            <SceneMenuBarItem
                                opensFloatingUi
                                onClick={() => {
                                    if (asDashboardTemplate) {
                                        dashboardTemplateModalLogic.actions.openCreate(asDashboardTemplate)
                                    }
                                }}
                                disabled={saveTemplateDisabled}
                                tooltip={saveTemplateTooltip}
                                data-attr={`${RESOURCE_TYPE}-menubar-save-as-template`}
                            >
                                <IconScreen />
                                Save as dashboard template
                            </SceneMenuBarItem>
                        )}
                        <SceneMenuBarPinItem dataAttrKey={RESOURCE_TYPE} />
                        {/* Toggle group — separated from regular Edit actions */}
                        <SceneMenuBarSeparator />
                        <SceneMenuBarCheckboxItem
                            checked={isPinned}
                            onCheckedChange={() => togglePinned()}
                            data-attr={`${RESOURCE_TYPE}-menubar-pin`}
                        >
                            Pinned
                        </SceneMenuBarCheckboxItem>
                        <SceneMenuBarCheckboxItem
                            checked={dashboardMode === DashboardMode.Fullscreen}
                            onCheckedChange={(checked) => {
                                setDashboardMode(
                                    checked ? DashboardMode.Fullscreen : null,
                                    DashboardEventSource.SceneCommonButtons
                                )
                            }}
                            data-attr={`${RESOURCE_TYPE}-menubar-fullscreen`}
                        >
                            Fullscreen
                        </SceneMenuBarCheckboxItem>
                    </SceneMenuBarMenu>
                )}
                {consistentHeader && showMetalytics && (
                    <SceneMenuBarMenu label="View" dataAttr={`${RESOURCE_TYPE}-menubar-view`}>
                        <SceneMenuBarItem
                            opensFloatingUi
                            onClick={() => openSidePanel(SidePanelTab.Activity, 'metalytics')}
                            data-attr={`${RESOURCE_TYPE}-menubar-metalytics`}
                        >
                            <IconPulse />
                            View metalytics
                        </SceneMenuBarItem>
                    </SceneMenuBarMenu>
                )}
                {showMetadataMenu && consistentHeader && (
                    <SceneMenuBarMenu label="Metadata" dataAttr={`${RESOURCE_TYPE}-menubar-metadata`}>
                        <SceneMenuBarTagsItem
                            tags={dashboard.tags}
                            onClick={() => setTagsDialogOpen(true)}
                            dataAttrKey={RESOURCE_TYPE}
                        />
                        <SceneMenuBarActivityItem
                            prefix="Created"
                            at={dashboard.created_at}
                            by={dashboard.created_by}
                        />
                    </SceneMenuBarMenu>
                )}
                {showMetadataMenu && !consistentHeader && (
                    <SceneMenuBarPopover
                        label="Metadata"
                        dataAttr={`${RESOURCE_TYPE}-menubar-metadata`}
                        contentClassName="w-80 p-2 flex flex-col gap-2"
                    >
                        <SceneTagsCombobox
                            onSave={(t) => updateDashboardTags(t)}
                            canEdit={canEditDashboard}
                            tags={dashboard?.tags}
                            dataAttrKey={RESOURCE_TYPE}
                            loading={isSavingTags}
                        />
                        <SceneActivityIndicator
                            at={dashboard?.created_at}
                            by={dashboard?.created_by}
                            prefix="Created"
                        />
                        {showMetalytics && (
                            <Button
                                type="button"
                                left
                                onClick={() => openSidePanel(SidePanelTab.Activity, 'metalytics')}
                                data-attr={`${RESOURCE_TYPE}-menubar-metalytics`}
                            >
                                <IconPulse />
                                View metalytics
                            </Button>
                        )}
                    </SceneMenuBarPopover>
                )}
            </SceneMenuBar>
            {collectionTarget && <AnalyticsCollectionDialogHost target={collectionTarget} />}
            {consistentHeader && (
                <SceneTagsDialog
                    open={tagsDialogOpen}
                    onOpenChange={setTagsDialogOpen}
                    description="Filter the dashboards list by tag to find this dashboard again."
                    onSave={(t) => updateDashboardTags(t)}
                    canEdit={canEditDashboard}
                    tags={dashboard.tags}
                    dataAttrKey={RESOURCE_TYPE}
                    loading={isSavingTags}
                />
            )}
        </>
    )
}
