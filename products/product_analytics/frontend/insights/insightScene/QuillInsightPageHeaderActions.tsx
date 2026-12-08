import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconPlus, IconWarning } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { insightDataLogic } from 'scenes/insights/insightDataLogic'
import { insightLogic } from 'scenes/insights/insightLogic'
import { insightSceneLogic } from 'scenes/insights/insightSceneLogic'
import { getOverrideWarningPropsForButton } from 'scenes/insights/utils'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType, InsightLogicProps, ItemMode } from '~/types'

import { insightModalsLogic } from 'products/product_analytics/frontend/insights/insightScene/insightModalsLogic'

import { InsightShareMenu } from './InsightShareMenu'
import { openInsightEditor } from './openInsightEditor'
import { QuillInsightSaveButton } from './QuillInsightSaveButton'

export function QuillInsightPageHeaderActions({
    insightLogicProps,
    isPersistedInsight,
    canCreateAlertForInsight,
    saveInsightToFolder,
    part,
}: {
    /** `page` is the scene header's first-row actions, and `tab` the second row's. */
    part: 'page' | 'tab'
    insightLogicProps: InsightLogicProps
    isPersistedInsight: boolean
    canCreateAlertForInsight: boolean
    saveInsightToFolder: (redirectToViewMode?: boolean) => void
}): JSX.Element | null {
    const { insightMode, filtersOverride, variablesOverride, dashboardId } = useValues(insightSceneLogic)
    const { setInsightMode } = useActions(insightSceneLogic)
    const {
        insightProps,
        canEditInsight,
        insight,
        insightChanged,
        insightSaving,
        hasDashboardItemId: isSavedInsight,
    } = useValues(insightLogic(insightLogicProps))
    const { saveAs } = useActions(insightLogic(insightLogicProps))
    const { openAddToDashboardModal, saveAndAddToDashboard } = useActions(insightModalsLogic(insightLogicProps))
    const { query, queryChanged } = useValues(insightDataLogic(insightProps))
    const { cancelChanges } = useActions(insightDataLogic(insightProps))
    const { push } = useActions(router)

    const overrideWarning = getOverrideWarningPropsForButton(query, filtersOverride, variablesOverride)

    const onEdit = (): void =>
        openInsightEditor({
            query,
            insightShortId: insight.short_id,
            dashboardId,
            queryChanged,
            enterEditMode: () => setInsightMode(ItemMode.Edit, null),
        })

    if (part === 'tab') {
        return insightMode !== ItemMode.Edit && isPersistedInsight ? (
            <>
                <InsightShareMenu insight={insight} compact />
                <Button
                    variant="outline"
                    size="sm"
                    data-attr="insight-add-to-dashboard-prominent-button"
                    onClick={() => openAddToDashboardModal()}
                >
                    <IconPlus />
                    Add to dashboard
                </Button>
                {canCreateAlertForInsight && (
                    <Button
                        variant="outline"
                        size="sm"
                        data-attr="insight-set-up-alert-button"
                        onClick={() => push(urls.insightAlerts(insight.short_id!))}
                    >
                        <IconWarning />
                        Set up alert
                    </Button>
                )}
            </>
        ) : null
    }

    return (
        <>
            {insightMode === ItemMode.Edit && isSavedInsight && (
                <Button
                    variant="outline"
                    onClick={() => {
                        cancelChanges()
                        setInsightMode(ItemMode.View, null)
                    }}
                    data-attr="insight-cancel-edit-button"
                >
                    Cancel
                </Button>
            )}

            {insightMode !== ItemMode.Edit ? (
                canEditInsight && (
                    <AccessControlAction
                        resourceType={AccessControlResourceType.Insight}
                        minAccessLevel={AccessControlLevel.Editor}
                        userAccessLevel={insight.user_access_level}
                    >
                        <Button
                            variant="primary"
                            onClick={onEdit}
                            tooltip={
                                typeof overrideWarning.tooltip === 'function'
                                    ? overrideWarning.tooltip()
                                    : overrideWarning.tooltip
                            }
                            data-attr="insight-edit-button"
                        >
                            {overrideWarning.icon}
                            Edit
                        </Button>
                    </AccessControlAction>
                )
            ) : (
                <QuillInsightSaveButton
                    saveAs={() => saveAs(undefined, undefined, 'Unfiled/Insights')}
                    saveInsight={saveInsightToFolder}
                    isSaved={isSavedInsight}
                    addingToDashboard={!insight.id && !!insight.dashboards?.length}
                    insightSaving={insightSaving}
                    insightChanged={insightChanged || queryChanged}
                    onSaveAndAddToDashboard={isPersistedInsight ? () => saveAndAddToDashboard() : undefined}
                />
            )}
        </>
    )
}
