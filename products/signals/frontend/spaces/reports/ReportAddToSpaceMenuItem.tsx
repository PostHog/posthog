import { useValues } from 'kea'

import { IconFolderOpen } from '@posthog/icons'
import { DropdownMenuItem } from '@posthog/quill'

import type { SignalReport } from '../../inbox/types'
import {
    openReportSpacesDialog,
    reportSpacesDialogLogic,
    SPACE_MEMBERSHIP_PENDING_REASON,
} from './reportSpacesDialogLogic'

export interface ReportAddToSpaceMenuItemProps {
    report: SignalReport
}

export function ReportAddToSpaceMenuItem({ report }: ReportAddToSpaceMenuItemProps): JSX.Element {
    const { pendingReportIds } = useValues(reportSpacesDialogLogic)
    const disabledReason = pendingReportIds.includes(report.id) ? SPACE_MEMBERSHIP_PENDING_REASON : undefined

    return (
        <DropdownMenuItem
            disabledReason={disabledReason}
            onClick={() => openReportSpacesDialog(report, 'report_page')}
            data-attr="inbox-report-action-add-to-space"
        >
            <IconFolderOpen />
            Add to space…
        </DropdownMenuItem>
    )
}
