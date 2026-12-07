import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconShare } from '@posthog/icons'
import { Badge, Button } from '@posthog/quill'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { DashboardEventSource } from 'lib/utils/eventUsageLogic'
import { dashboardLogic } from 'scenes/dashboard/dashboardLogic'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType, DashboardMode } from '~/types'

import { DashboardLayoutUndoButton } from './DashboardLayoutUndoButton'
import { DashboardShortcuts } from './DashboardShortcuts'
import { QuillDashboardAddTileButton } from './QuillDashboardAddTileButton'
import { QuillDashboardCustomizeButton } from './QuillDashboardCustomizeButton'
import { QuillDashboardSubscribeButton } from './QuillDashboardSubscribeButton'

/**
 * `page` is the title row's actions and `tab` the second row's, for the consistent scene header. `all` keeps the
 * single-row header.
 */
export function QuillDashboardHeaderActions({ part = 'all' }: { part?: 'all' | 'page' | 'tab' }): JSX.Element | null {
    const { dashboard, dashboardEditing, dashboardMode, dashboardLoading, canEditDashboard, tiles } =
        useValues(dashboardLogic)
    const { setDashboardMode } = useActions(dashboardLogic)
    const { push } = useActions(router)

    if (!dashboard) {
        return null
    }

    if (part === 'tab' && dashboardMode === DashboardMode.Fullscreen && !dashboardEditing) {
        return null
    }

    if (dashboardMode === DashboardMode.Fullscreen && !dashboardEditing) {
        return (
            <Button
                variant="outline"
                onClick={() => setDashboardMode(null, DashboardEventSource.DashboardHeaderExitFullscreen)}
                data-attr="dashboard-exit-presentation-mode"
                disabled={dashboardLoading}
            >
                Exit full screen
            </Button>
        )
    }

    const sharingDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.SharingConfiguration,
        AccessControlLevel.Viewer
    )

    const compact = part === 'tab'
    const share = !dashboardEditing && (tiles.length > 0 || dashboard.is_shared) && (
        <Button
            variant="outline"
            size={compact ? 'sm' : undefined}
            data-attr="dashboard-share-button"
            onClick={() => push(urls.dashboardSharing(dashboard.id))}
            disabledReason={sharingDisabledReason}
        >
            {dashboard.is_shared ? <Badge variant="success">On</Badge> : <IconShare />}
            <span>{dashboard.is_shared ? 'Sharing' : 'Share'}</span>
        </Button>
    )

    if (part === 'page') {
        return (
            <>
                <QuillDashboardAddTileButton />
            </>
        )
    }

    return (
        <>
            <QuillDashboardSubscribeButton compact={compact} />
            <DashboardLayoutUndoButton />
            {part === 'all' && <DashboardShortcuts />}
            {share}
            {canEditDashboard && tiles.length > 0 && <QuillDashboardCustomizeButton compact={compact} />}
            {part === 'all' && <QuillDashboardAddTileButton />}
        </>
    )
}
