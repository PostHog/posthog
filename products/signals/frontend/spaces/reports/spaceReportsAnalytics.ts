import posthog from 'posthog-js'

import { INBOX_CLIENT } from '../../inbox/inboxAnalytics'
import type { SpaceId } from '../spaceTypes'

// pinned: analytics event names for Self-driving spaces reports
export const SPACE_REPORTS_EVENTS = {
    FILTER_CHANGED: 'Inbox space filter changed',
    DIALOG_OPENED: 'Inbox report spaces dialog opened',
    SPACES_UPDATED: 'Inbox report spaces updated',
    REMOVED_FROM_SPACE: 'Inbox report removed from space',
} as const

export type ReportSpacesDialogSurface = 'inbox_row' | 'report_page' | 'space_row'

export function captureInboxSpaceFilterChanged(spaceId: SpaceId | null): void {
    posthog.capture(SPACE_REPORTS_EVENTS.FILTER_CHANGED, {
        inbox_client: INBOX_CLIENT,
        has_space: spaceId !== null,
        space_id: spaceId,
    })
}

export function captureReportSpacesDialogOpened(
    reportId: string,
    surface: ReportSpacesDialogSurface,
    currentSpaceCount: number
): void {
    posthog.capture(SPACE_REPORTS_EVENTS.DIALOG_OPENED, {
        inbox_client: INBOX_CLIENT,
        report_id: reportId,
        surface,
        current_space_count: currentSpaceCount,
    })
}

export function captureReportSpacesUpdated(
    reportId: string,
    addedCount: number,
    removedCount: number,
    surface: ReportSpacesDialogSurface | null
): void {
    posthog.capture(SPACE_REPORTS_EVENTS.SPACES_UPDATED, {
        inbox_client: INBOX_CLIENT,
        report_id: reportId,
        added_count: addedCount,
        removed_count: removedCount,
        surface,
    })
}

export function captureReportRemovedFromSpace(spaceId: SpaceId, reportId: string): void {
    posthog.capture(SPACE_REPORTS_EVENTS.REMOVED_FROM_SPACE, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        report_id: reportId,
    })
}
