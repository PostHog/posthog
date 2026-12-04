import { useValues } from 'kea'
import { useRef } from 'react'

import { Heading, Text } from '@posthog/quill'

import { SignalReport } from 'products/signals/frontend/inbox/types'
import { reportSummaryLead } from 'products/signals/frontend/inbox/utils/reportSummary'

import { TodayEvidenceAge } from './TodayEvidenceAge'
import { TodayMarkedText } from './TodayMarkedText'
import { todayReportLogic } from './todayReportLogic'
import { reportTitle } from './todaySignalReports'

export function TodayReportTitle({
    report,
    followSummary = false,
}: {
    report: SignalReport
    /** Re-derive the lead when the summary changes after the page loaded, for a caller whose report updates live. */
    followSummary?: boolean
}): JSX.Element {
    const { page, lead: pageLead, leadMarks, shownKeyClauses } = useValues(todayReportLogic({ reportId: report.id }))
    // The page loads once, so a summary rewritten while the report is open would leave its lead behind.
    // The rewritten lead shows without the marks, which were found in the old text.
    const pageLoadedWith = useRef<{ page: object; summary: SignalReport['summary'] } | null>(null)
    if (page && pageLoadedWith.current?.page !== page) {
        pageLoadedWith.current = { page, summary: report.summary }
    }
    const summaryChanged =
        followSummary && !!pageLoadedWith.current && pageLoadedWith.current.summary !== report.summary
    const lead = summaryChanged ? reportSummaryLead(report.summary) : pageLead
    const stillInvestigating = !report.summary?.trim()

    return (
        <div className="flex flex-col gap-2">
            <Heading size="xl" render={<h1 />} className="leading-snug text-balance">
                {reportTitle(report)}
            </Heading>
            {lead && (
                <div data-today-figures>
                    <Text size="sm" render={<p />} className="leading-relaxed text-pretty">
                        <TodayMarkedText
                            markdown={lead}
                            marked={summaryChanged ? [] : leadMarks}
                            keyClauses={summaryChanged ? [] : (shownKeyClauses?.lead ?? [])}
                            reportId={report.id}
                        />
                    </Text>
                </div>
            )}
            {stillInvestigating && (
                <Text variant="muted" render={<p />}>
                    No summary yet. An agent is still investigating.
                </Text>
            )}
            <TodayEvidenceAge report={report} />
        </div>
    )
}
