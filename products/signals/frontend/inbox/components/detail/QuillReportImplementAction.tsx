import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { LemonButton, LemonModal } from '@posthog/lemon-ui'

import { TodayPrimaryAction } from 'scenes/project-homepage/today/todayNextStep'
import { todayReportLogic } from 'scenes/project-homepage/today/todayReportLogic'
import { TodayReportPrimaryAction } from 'scenes/project-homepage/today/TodayReportPrimaryAction'

import { captureInboxReportAction } from '../../inboxAnalytics'
import { inboxTaskKickoffLogic } from '../../inboxTaskKickoffLogic'
import { reportGithubAccessLogic } from '../../logics/reportGithubAccessLogic'
import { SignalReport } from '../../types'
import { ReportGithubConnection } from './ReportGithubConnection'
import { ReportRepositorySelection } from './ReportRepositorySelection'

/** Starts an implementation the way the Implement button does: it repairs GitHub access and asks for a repository first. */
export function QuillReportImplementAction({
    primary,
    report,
    reportUrl,
    isSample,
    startReason,
}: {
    primary: TodayPrimaryAction
    report: SignalReport
    reportUrl: string
    isSample: boolean
    startReason: string | null
}): JSX.Element {
    const accessLogic = reportGithubAccessLogic({ report, surface: 'detail_pane' })
    const {
        disabledReason: githubDisabledReason,
        repairNeeded,
        connectionOpen,
        repositoryRequired,
        repositorySelectionRequests,
        selectedRepository,
    } = useValues(accessLogic)
    const { setConnectionOpen } = useActions(accessLogic)
    const { isCreatingPr } = useValues(inboxTaskKickoffLogic)
    const { startWithPostHog } = useActions(todayReportLogic({ reportId: report.id }))
    const [pickerOpen, setPickerOpen] = useState(false)
    // A repair opens the GitHub connection on click, so it leaves the start enabled.
    const disabledReason = startReason ?? (repairNeeded ? null : githubDisabledReason)

    // The task request can come back without a repository, and then the kickoff asks for one here.
    useEffect(() => {
        if (repositorySelectionRequests > 0) {
            setPickerOpen(true)
        }
    }, [repositorySelectionRequests])

    const start = (): void => {
        captureInboxReportAction({
            report,
            actionType: 'implementation_button_clicked',
            surface: 'detail_pane',
            extra: { button_action: 'implement', button_position: 'header' },
        })
        if (repairNeeded) {
            setPickerOpen(false)
            setConnectionOpen(true)
            return
        }
        if (repositoryRequired && !selectedRepository) {
            setPickerOpen(true)
            return
        }
        setPickerOpen(false)
        startWithPostHog('detail_pane', repositoryRequired ? selectedRepository : undefined)
    }

    return (
        <>
            <TodayReportPrimaryAction
                primary={primary}
                report={report}
                reportUrl={reportUrl}
                isSample={isSample}
                startReason={disabledReason}
                surface="detail_pane"
                onStart={start}
            />
            <LemonModal
                title="Select a repository"
                isOpen={pickerOpen && !connectionOpen}
                onClose={() => setPickerOpen(false)}
                footer={
                    <>
                        <LemonButton type="secondary" onClick={() => setPickerOpen(false)}>
                            Cancel
                        </LemonButton>
                        <LemonButton
                            type="primary"
                            onClick={start}
                            loading={isCreatingPr}
                            disabledReason={
                                disabledReason ?? (selectedRepository ? null : 'Select a repository to continue.')
                            }
                            data-attr="inbox-report-create-pr-submit"
                        >
                            Implement with PostHog
                        </LemonButton>
                    </>
                }
            >
                <div className="max-w-xl">
                    <ReportRepositorySelection
                        report={report}
                        surface="detail_pane"
                        onConnect={() => {
                            setPickerOpen(false)
                            setConnectionOpen(true)
                        }}
                        integrationDisabledReason={isCreatingPr ? 'Starting implementation' : undefined}
                    />
                </div>
            </LemonModal>
            <ReportGithubConnection report={report} surface="detail_pane" />
        </>
    )
}
