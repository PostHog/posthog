import { useActions, useValues } from 'kea'
import { useCallback } from 'react'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'

import type { MenuAction } from 'products/dashboards_v2/frontend/menu/menuAction'

import { accountViewTemplatesConfigLogic } from '../CustomerAnalyticsConfigurationScene/account/accountViewTemplatesConfigLogic'
import { accountDashboardLogic } from './accountDashboardLogic'
import { accountDashboardViewLogic } from './accountDashboardViewLogic'
import { accountViewsLogic } from './accountViewsLogic'

const MANAGE_REASON = 'Only the view creator or a project admin can do this.'
const EDIT_REASON = "You don't have permission to edit this view"

interface AccountViewMenuActionsProps {
    projectId: number
    viewId: string
    accountId: string
}

/** The account view's own entries for the dashboard's ⋯ menu, around the ones dashboards v2 builds in. */
export function useAccountViewMenuActions({
    projectId,
    viewId,
    accountId,
}: AccountViewMenuActionsProps): (actions: MenuAction[]) => MenuAction[] {
    const viewLogic = accountDashboardViewLogic({ projectId, viewId })
    const { name, canEdit, canManageView, visibility, duplicating, deleting, syncedWithTemplate, sourceTemplate } =
        useValues(viewLogic)
    const { setVisibility, duplicateView, copyLink, setDeleteConfirmOpen, stopSyncing, setSyncConfirmOpen } =
        useActions(viewLogic)
    const { setNamingViewId } = useActions(accountDashboardLogic)
    const { config, configDraft, configSaving } = useValues(accountViewsLogic({ projectId }))
    const { setConfigDraft, saveConfig } = useActions(accountViewsLogic({ projectId }))
    const { openCreateDialog, setDraft } = useActions(accountViewTemplatesConfigLogic({ projectId }))
    const templateRestriction = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })
    const tabId = `view:${viewId}`
    const isDefault = config?.account_detail_tabs.default_tab_id === tabId

    return useCallback(
        (actions: MenuAction[]): MenuAction[] => {
            const view = actions.filter((action) => action.group === 'view')
            const others = actions.filter((action) => action.group !== 'view')
            return [
                {
                    key: 'rename',
                    label: 'Rename',
                    dataAttr: 'account-view-menu-rename',
                    disabledReason: canEdit ? null : EDIT_REASON,
                    onSelect: () => setNamingViewId(viewId),
                },
                {
                    key: 'duplicate',
                    label: 'Duplicate',
                    dataAttr: 'account-view-menu-duplicate',
                    disabledReason: duplicating ? 'Duplicating this view' : null,
                    onSelect: () => duplicateView(accountId),
                },
                {
                    key: 'default-view',
                    label: 'Set as default view',
                    dataAttr: 'account-view-menu-default',
                    ...(configSaving
                        ? { disabledReason: 'Saving your default view', loading: true as const }
                        : { disabledReason: !config ? 'Loading your tab settings' : null }),
                    checked: isDefault,
                    onSelect: () => {
                        setConfigDraft({ ...configDraft, default_tab_id: isDefault ? null : tabId })
                        saveConfig()
                    },
                },
                ...(!sourceTemplate
                    ? []
                    : syncedWithTemplate
                      ? [
                            {
                                key: 'stop-sync',
                                label: 'Stop syncing',
                                dataAttr: 'account-view-menu-stop-sync',
                                disabledReason: canEdit ? null : EDIT_REASON,
                                onSelect: stopSyncing,
                            },
                        ]
                      : [
                            {
                                key: 'sync',
                                label: 'Sync with template',
                                dataAttr: 'account-view-menu-sync',
                                disabledReason: canEdit ? null : EDIT_REASON,
                                onSelect: () => setSyncConfirmOpen(true),
                            },
                        ]),
                {
                    key: 'save-as-template',
                    label: 'Save as template',
                    dataAttr: 'account-view-menu-save-template',
                    disabledReason: templateRestriction ? 'Only project admins can save templates.' : null,
                    onSelect: () => {
                        openCreateDialog()
                        setDraft({ name, source: 'view', sourceViewId: viewId })
                    },
                },
                ...view,
                {
                    key: 'visibility',
                    label: visibility === 'team' ? 'Make private' : 'Share with team',
                    dataAttr: visibility === 'team' ? 'account-view-menu-make-private' : 'account-view-menu-share',
                    group: 'view',
                    disabledReason: canManageView ? null : MANAGE_REASON,
                    onSelect: () => setVisibility(visibility === 'team' ? 'private' : 'team'),
                },
                {
                    key: 'copy-link',
                    label: 'Copy link',
                    dataAttr: 'account-view-menu-copy-link',
                    group: 'view',
                    disabledReason: null,
                    onSelect: copyLink,
                },
                ...others,
                {
                    key: 'delete',
                    label: 'Delete view',
                    dataAttr: 'account-view-menu-delete',
                    destructive: true,
                    disabledReason: !canManageView ? MANAGE_REASON : deleting ? 'Deleting this view' : null,
                    onSelect: () => setDeleteConfirmOpen(true),
                },
            ]
        },
        [
            accountId,
            canEdit,
            canManageView,
            config,
            configDraft,
            configSaving,
            copyLink,
            deleting,
            duplicateView,
            duplicating,
            isDefault,
            name,
            openCreateDialog,
            saveConfig,
            setConfigDraft,
            setDeleteConfirmOpen,
            setDraft,
            setNamingViewId,
            setSyncConfirmOpen,
            setVisibility,
            sourceTemplate,
            stopSyncing,
            syncedWithTemplate,
            tabId,
            templateRestriction,
            viewId,
            visibility,
        ]
    )
}
