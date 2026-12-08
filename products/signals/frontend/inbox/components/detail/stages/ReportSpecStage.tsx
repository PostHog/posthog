import { ReactNode, useState } from 'react'

import { Button, Skeleton, Text } from '@posthog/quill'

import { SignalNode } from 'scenes/debug/signals/types'

import { SignalReport } from '../../../types'
import { parseReportSummary, reportProblemMarkdown, ReportSummarySectionKind } from '../../../utils/reportSummary'
import { ReportSourceSuggestion } from '../ReportSourceSuggestion'
import { ReportEvidenceRow } from './ReportEvidenceRow'
import { ReportImpactCards } from './ReportImpactCards'
import { ReportStageDetails } from './ReportStageDetails'
import { ReportStageProse } from './ReportStageProse'
import { ReportStageSectionTitle } from './ReportStageSectionTitle'

// A report can hold thousands of signals and the endpoint returns all of them, so rows mount a page at a time.
const EVIDENCE_PREVIEW_COUNT = 5
const EVIDENCE_PAGE_SIZE = 20

/** What is wrong and why it matters: the problem, the figures that size it, and the evidence behind it. */
export function ReportSpecStage({
    report,
    signals,
    signalsError,
    onSignalsRetry,
    children,
}: {
    report: SignalReport
    /** Null while the evidence loads or after it failed to load. */
    signals: SignalNode[] | null
    signalsError?: string | null
    onSignalsRetry?: () => void
    /** The detail lines of this stage. */
    children?: ReactNode
}): JSX.Element {
    const summary = parseReportSummary(report.summary)
    const sectionBody = (kind: ReportSummarySectionKind): string | null =>
        summary.sections.find((section) => section.kind === kind)?.body ?? null
    const problem = reportProblemMarkdown(report.summary)
    const impact = sectionBody('impact')
    const primaryMetric = report.metrics?.find((metric) => metric.role === 'primary') ?? null
    const [shownCount, setShownCount] = useState(EVIDENCE_PREVIEW_COUNT)
    const evidence = [...(signals ?? [])].sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp))
    const shownEvidence = evidence.slice(0, shownCount)
    const nextPageCount = Math.min(evidence.length - shownEvidence.length, EVIDENCE_PAGE_SIZE)

    return (
        <div className="flex flex-col gap-8">
            <section className="flex flex-col gap-3" aria-label="Problem">
                <ReportStageSectionTitle>Problem</ReportStageSectionTitle>
                {/* The lead is under the title on every stage, so the problem does not repeat it. */}
                {problem ? (
                    <ReportStageProse markdown={problem} />
                ) : (
                    <Text size="sm" variant="muted" render={<p className="m-0" />}>
                        No summary yet. An agent is still investigating.
                    </Text>
                )}
            </section>

            {primaryMetric && (
                <ReportImpactCards metric={primaryMetric} expectedImpact={sectionBody('expected-impact')} />
            )}

            {impact && (
                <section className="flex flex-col gap-3" aria-label="Impact">
                    <ReportStageSectionTitle>Impact</ReportStageSectionTitle>
                    <ReportStageProse markdown={impact} />
                </section>
            )}

            <section className="flex flex-col gap-1" aria-label="Evidence" data-attr="inbox-report-evidence">
                <div className="flex items-baseline gap-2">
                    <ReportStageSectionTitle>Evidence</ReportStageSectionTitle>
                    <Text size="sm" variant="muted" render={<span />} className="tabular-nums">
                        {String(report.signal_count)}
                    </Text>
                </div>
                {signals === null && signalsError ? (
                    <div className="flex flex-wrap items-center gap-2 py-2" data-attr="inbox-report-evidence-error">
                        <Text size="sm" variant="muted" render={<p className="m-0" />}>
                            {signalsError}
                        </Text>
                        {onSignalsRetry && (
                            <Button size="sm" variant="outline" onClick={() => onSignalsRetry()}>
                                Try again
                            </Button>
                        )}
                    </div>
                ) : signals === null ? (
                    <div className="flex flex-col gap-2 py-2" aria-busy>
                        <Skeleton className="h-3.5 w-full" />
                        <Skeleton className="h-3.5 w-2/3" />
                    </div>
                ) : evidence.length === 0 ? (
                    <Text size="sm" variant="muted" render={<p className="m-0" />}>
                        No signals are attached to this report yet.
                    </Text>
                ) : (
                    <>
                        <div className="-mx-2 flex flex-col">
                            {shownEvidence.map((signal) => (
                                <ReportEvidenceRow key={signal.signal_id} signal={signal} />
                            ))}
                        </div>
                        {nextPageCount > 0 && (
                            <Button
                                variant="link-muted"
                                size="sm"
                                className="-ms-2 self-start"
                                onClick={() => setShownCount(shownEvidence.length + nextPageCount)}
                                data-attr="inbox-report-evidence-show-more"
                            >
                                {`Show ${nextPageCount} more`}
                            </Button>
                        )}
                    </>
                )}
                {report.source_suggestion && (
                    <div className="pt-2">
                        <ReportSourceSuggestion report={report} suggestion={report.source_suggestion} />
                    </div>
                )}
            </section>
            <ReportStageDetails>{children}</ReportStageDetails>
        </div>
    )
}
