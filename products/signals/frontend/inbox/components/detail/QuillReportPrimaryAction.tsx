import { useValues } from 'kea'

import { reportWorkKind, startDisabledReason, todayNextStep } from 'scenes/project-homepage/today/todayNextStep'
import { todayReportLogic } from 'scenes/project-homepage/today/todayReportLogic'
import { TodayReportPrimaryAction } from 'scenes/project-homepage/today/TodayReportPrimaryAction'

import { inboxTaskKickoffLogic } from '../../inboxTaskKickoffLogic'
import { inboxReportDetailLogic } from '../../logics/inboxReportDetailLogic'
import { SignalReport } from '../../types'
import { QuillReportImplementAction } from './QuillReportImplementAction'

/** The one primary action of the report. It follows the state of the work, not the stage in view. */
export function QuillReportPrimaryAction({ report }: { report: SignalReport }): JSX.Element | null {
    const { reportTaskToOpen, implementationSlotClaim, selectedPullRequest } = useValues(
        inboxReportDetailLogic({ reportId: report.id, report })
    )
    const { createPrDisabledReason, aiConsentDisabledReason } = useValues(inboxTaskKickoffLogic)
    const { reportState, reportUrl, isSample, page } = useValues(todayReportLogic({ reportId: report.id }))
    const task = reportTaskToOpen?.task
    const { primary, taskPickedUp } = todayNextStep(report, {
        namedPullRequest: page?.named_pull_request ?? null,
        solutionNamesPullRequest: page?.solution_names_pull_request ?? false,
        slotClaimed: implementationSlotClaim !== null,
        runningTask: task?.latest_run ? { taskId: task.id, runId: task.latest_run.id } : null,
        pullRequest: selectedPullRequest,
    })

    if (reportState !== 'open' || !primary) {
        return null
    }

    const startReason = startDisabledReason(report, taskPickedUp, { createPrDisabledReason, aiConsentDisabledReason })
    if (primary.kind === 'start' && !isSample && reportWorkKind(report) === 'implement') {
        return (
            <QuillReportImplementAction
                primary={primary}
                report={report}
                reportUrl={reportUrl}
                isSample={isSample}
                startReason={startReason}
            />
        )
    }
    return (
        <TodayReportPrimaryAction
            primary={primary}
            report={report}
            reportUrl={reportUrl}
            isSample={isSample}
            startReason={startReason}
            surface="detail_pane"
        />
    )
}
