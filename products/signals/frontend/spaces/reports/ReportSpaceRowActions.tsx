import { useValues } from 'kea'

import { Button, DropdownMenuItem } from '@posthog/quill'

import type { SignalReport } from '../../inbox/types'
import {
    openReportSpacesDialog,
    reportSpacesDialogLogic,
    SPACE_MEMBERSHIP_PENDING_REASON,
} from './reportSpacesDialogLogic'
import type { ReportSpacesDialogSurface } from './spaceReportsAnalytics'

export interface ReportSpaceRowActionsProps {
    report: SignalReport
    layout: 'inline' | 'menu'
    onRemoveFromSpace?: () => void
}

export function ReportSpaceRowActions({ report, layout, onRemoveFromSpace }: ReportSpaceRowActionsProps): JSX.Element {
    const { pendingReportIds } = useValues(reportSpacesDialogLogic)
    const disabledReason = pendingReportIds.includes(report.id) ? SPACE_MEMBERSHIP_PENDING_REASON : undefined
    const surface: ReportSpacesDialogSurface = onRemoveFromSpace ? 'space_row' : 'inbox_row'

    if (layout === 'menu') {
        return (
            <>
                <DropdownMenuItem
                    disabledReason={disabledReason}
                    onClick={() => openReportSpacesDialog(report, surface)}
                    data-attr="inbox-report-row-add-to-space"
                >
                    Add to space…
                </DropdownMenuItem>
                {onRemoveFromSpace && (
                    <DropdownMenuItem
                        variant="destructive"
                        disabledReason={disabledReason}
                        onClick={onRemoveFromSpace}
                        data-attr="inbox-report-row-remove-from-space"
                    >
                        Remove from this space
                    </DropdownMenuItem>
                )}
            </>
        )
    }

    return (
        <>
            <Button
                size="sm"
                variant="link-muted"
                disabledReason={disabledReason}
                onClick={() => openReportSpacesDialog(report, surface)}
                data-attr="inbox-report-row-add-to-space"
            >
                Add to space…
            </Button>
            {onRemoveFromSpace && (
                <Button
                    size="sm"
                    variant="link-muted"
                    disabledReason={disabledReason}
                    onClick={onRemoveFromSpace}
                    data-attr="inbox-report-row-remove-from-space"
                >
                    Remove from this space
                </Button>
            )}
        </>
    )
}
