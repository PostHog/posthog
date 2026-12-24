import { BindLogic, useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { ReactNode } from 'react'

import { IconSearch, IconTrends } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSelect, LemonTabs, LemonTextArea, Link } from '@posthog/lemon-ui'

import { FlaggedFeature } from 'lib/components/FlaggedFeature'
import { TZLabel } from 'lib/components/TZLabel'
import { FEATURE_FLAGS } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { addProjectIdIfMissing } from 'lib/utils/kea-router'
import { SignalNode } from 'scenes/debug/signals/types'
import { urls } from 'scenes/urls'

import { useAttachedContext } from 'products/posthog_ai/frontend/api/logics'
import type { SignalReportCheckApi } from 'products/signals/frontend/generated/api.schemas'

import { captureInboxReportAction } from '../../inboxAnalytics'
import { inboxSceneLogic } from '../../inboxSceneLogic'
import { inboxDetailLayoutLogic } from '../../logics/inboxDetailLayoutLogic'
import { inboxFiltersLogic } from '../../logics/inboxFiltersLogic'
import { inboxReportDetailLogic } from '../../logics/inboxReportDetailLogic'
import { PR_MONITORING_NOTE_MAX_CHARS, pullRequestsLogic } from '../../logics/pullRequestsLogic'
import { SignalCard } from '../../SignalCard'
import { SignalReport, SignalReportStatus } from '../../types'
import { inboxReportBackLabel } from '../../utils/inboxReportUrls'
import { canCreateImplementationPr } from '../../utils/reportActions'
import {
    ReportPullRequestRef,
    displayConventionalCommitTitle,
    parsePrUrlParts,
    prFilesUrl,
    safeHttpUrl,
} from '../../utils/reportPresentation'
import { prMonitoringWindowExpiredReason, reportPullRequests } from '../../utils/reportPullRequests'
import { useSelfDrivingQuillUi } from '../../utils/selfDrivingQuillUi'
import { ReportTagChips } from '../badges/ReportTagChips'
import { SignalReportActionabilityBadge } from '../badges/SignalReportActionabilityBadge'
import { SignalReportBillingBadge } from '../badges/SignalReportBillingBadge'
import { SignalReportPriorityBadge } from '../badges/SignalReportPriorityBadge'
import { isStatusRedundantWithActionability, SignalReportStatusBadge } from '../badges/SignalReportStatusBadge'
import { ReportSpendSection } from '../spend/ReportSpendSection'
import { CommitContent, latestPrMonitoringGuidanceQuestion } from './artefactTypes'
import { DetailSection } from './DetailSection'
import { ImplementButton } from './ImplementButton'
import { OpenPullRequestButton } from './OpenPullRequestButton'
import { PrChecksSection } from './PrChecksSection'
import { PrCommentsSection } from './PrCommentsSection'
import { PullRequestDiffPending, PullRequestDiffStat, PullRequestDiffStatSkeleton } from './PullRequestDiffPanel'
import { PullRequestFilesChanged } from './PullRequestFilesChanged'
import { QuillReportAgentDecisionsLine } from './QuillReportAgentDecisionsLine'
import { QuillReportDetail } from './QuillReportDetail'
import { QuillReportDetailHeader } from './QuillReportDetailHeader'
import { QuillReportFilesChangedLine } from './QuillReportFilesChangedLine'
import { QuillReportFullReportLine } from './QuillReportFullReportLine'
import { ReportActivitySection } from './ReportActivitySection'
import { ReportChart } from './ReportChart'
import { ReportChartsContext } from './reportChartsContext'
import { ReportChecksSection } from './ReportChecksSection'
import { ReportClaimPill } from './ReportClaimPill'
import { useReportDetailActions } from './ReportDetailActions'
import { ReportDetailToolbar } from './ReportDetailToolbar'
import { ReportExpectedImpact } from './ReportExpectedImpact'
import { ReportFeedbackFooter } from './ReportFeedbackFooter'
import { ReportImpactMetrics } from './ReportImpactMetrics'
import { ReportNotesSection } from './ReportNotesSection'
import { ReportPlanBlock } from './ReportPlanBlock'
import { ReportPrimaryMetric } from './ReportPrimaryMetric'
import { ReportSourceSuggestion } from './ReportSourceSuggestion'
import { ReportStatusSection } from './ReportStatusSection'
import { ReportSummaryBody } from './ReportSummaryBody'
import { ReportTasksSection } from './ReportTasksSection'
import { availableReportStages } from './stages/reportStages'
import { SuggestedReviewersSection } from './SuggestedReviewersSection'
import { TrackerIssueNote } from './TrackerIssueNote'

/**
 * Status / priority / actionability badges for a report's detail header. Mirrors desktop `InboxDetailFrame`.
 * The judgment rationale (when present) is sourced from the detail logic's loaded artefacts and surfaced by
 * a circled help icon overlaying the chip's top-right corner; the chip is then hoverable for the rationale.
 */
export function ReportDetailBadges({
    report,
    priorityExplanation,
    actionabilityExplanation,
}: {
    report: SignalReport
    priorityExplanation?: string | null
    actionabilityExplanation?: string | null
}): JSX.Element {
    return (
        <>
            <SignalReportPriorityBadge priority={report.priority} explanation={priorityExplanation} />
            {!isStatusRedundantWithActionability(report.status, report.actionability) && (
                <SignalReportStatusBadge status={report.status} suppressionSource={report.suppression_source} />
            )}
            <SignalReportActionabilityBadge
                actionability={report.actionability}
                explanation={actionabilityExplanation}
            />
            <SignalReportBillingBadge report={report} />
        </>
    )
}

/** Placeholder finding rows shown while the signals query is in flight, sized to the known count. */
function EvidenceSkeleton({ count }: { count: number }): JSX.Element {
    const rows = Math.max(1, Math.min(count, 2))
    return (
        <div className="flex flex-col gap-3" aria-hidden>
            {Array.from({ length: rows }).map((_, i) => (
                <div
                    key={i}
                    className="flex flex-col gap-2 rounded border border-primary bg-surface-primary px-3 py-2.5"
                >
                    <div className="h-3 w-1/3 rounded bg-fill-highlight-100 animate-pulse" />
                    <div className="h-2.5 w-4/5 rounded bg-fill-highlight-50 animate-pulse" />
                </div>
            ))}
        </div>
    )
}

const PR_GUIDANCE_COPY = {
    retry: {
        placeholder: 'Optional: name the event, property, or action to monitor.',
        button: 'Retry research',
    },
    guidance: {
        placeholder: 'Example: monitor the checkout_submitted event or failure rate on /api/checkout.',
        button: 'Run with guidance',
    },
} as const

function prGuidancePrompt(isRetry: boolean, guidanceQuestion: string | null): string {
    if (isRetry) {
        return 'Monitoring research stopped before saving a check. Retry as-is, or add guidance on what to monitor.'
    }
    return guidanceQuestion ?? 'Tell PostHog which event, property, or action to monitor for this pull request.'
}

function prGuidanceDisabledReason(
    isRetry: boolean,
    draftNote: string,
    expiredReason: string | undefined
): string | undefined {
    if (expiredReason) {
        return expiredReason
    }
    return !isRetry && !draftNote.trim() ? 'Add guidance on what PostHog should monitor' : undefined
}

function isUnmeasuredPrReport(
    report: SignalReport,
    prUrl: string,
    reportChecks: SignalReportCheckApi[] | null,
    reportChecksError: boolean
): boolean {
    if (report.signal_count > 0 || (report.metrics ?? []).length > 0) {
        return false
    }
    if (reportChecks === null || reportChecksError || reportChecks.length > 0) {
        return false
    }
    return (report.pull_requests ?? []).every((pr) => pr.url !== prUrl || pr.state !== 'closed')
}

function PrMonitoringGuidanceForm({
    prUrl,
    isRetry,
    expiredReason,
}: {
    prUrl: string
    isRetry: boolean
    expiredReason: string | undefined
}): JSX.Element {
    const { reportArtefacts } = useValues(inboxReportDetailLogic)
    const { draftNotes, monitoringUrls } = useValues(pullRequestsLogic)
    const { monitorPR, setDraftNote } = useActions(pullRequestsLogic)
    const draftNote = draftNotes[prUrl] ?? ''
    const isSubmitting = Boolean(monitoringUrls[prUrl])
    const disabledReason = prGuidanceDisabledReason(isRetry, draftNote, expiredReason)
    const promptCopy = prGuidancePrompt(isRetry, latestPrMonitoringGuidanceQuestion(reportArtefacts))
    const copy = PR_GUIDANCE_COPY[isRetry ? 'retry' : 'guidance']

    return (
        <div
            data-attr="inbox-report-pr-guidance"
            className="flex flex-col gap-2.5 rounded border border-primary bg-surface-secondary p-3.5"
        >
            <p className="m-0 whitespace-pre-line text-sm text-secondary">{promptCopy}</p>
            <LemonTextArea
                minRows={2}
                maxRows={5}
                maxLength={PR_MONITORING_NOTE_MAX_CHARS}
                value={draftNote}
                disabled={isSubmitting || Boolean(expiredReason)}
                aria-label="Monitoring guidance"
                data-attr="inbox-report-pr-guidance-input"
                placeholder={copy.placeholder}
                onChange={(value) => setDraftNote(prUrl, value)}
                onPressCmdEnter={() => {
                    if (!isSubmitting && !disabledReason) {
                        monitorPR(prUrl)
                    }
                }}
            />
            <div className="flex justify-end">
                <LemonButton
                    size="small"
                    type="primary"
                    loading={isSubmitting}
                    disabledReason={disabledReason}
                    data-attr="inbox-report-pr-guidance-submit"
                    onClick={() => monitorPR(prUrl)}
                >
                    {copy.button}
                </LemonButton>
            </div>
        </div>
    )
}

function PrMonitoringGuidance({
    report,
    pullRequest,
    reportChecks,
    reportChecksError,
}: {
    report: SignalReport
    pullRequest: ReportPullRequestRef | undefined
    reportChecks: SignalReportCheckApi[] | null
    reportChecksError: boolean
}): JSX.Element | null {
    const enabled = useFeatureFlag('SIGNALS_MONITOR_PR')
    const isRetry = report.status === SignalReportStatus.FAILED
    const isGuidance = report.status === SignalReportStatus.PENDING_INPUT
    if (!enabled || (!isGuidance && !isRetry) || !pullRequest) {
        return null
    }
    if (!isUnmeasuredPrReport(report, pullRequest.prUrl, reportChecks, reportChecksError)) {
        return null
    }
    return (
        <PrMonitoringGuidanceForm
            prUrl={pullRequest.prUrl}
            isRetry={isRetry}
            expiredReason={prMonitoringWindowExpiredReason(report, pullRequest.prUrl)}
        />
    )
}

/** Column classes shared by the frame and its skeleton, so the two can't drift apart. */
const DETAIL_PAGE_CLASS = '@container w-full max-w-[calc(160ch+5rem)] mx-auto px-6 pb-4 text-sm'
const DETAIL_CONTAINER_CLASS =
    'flex flex-col rounded-lg border border-primary bg-surface-primary @5xl:flex-row @5xl:items-start'
// The evidence rail: first in the DOM so it leads on wide layouts, ordered after the summary when
// the columns stack, because reading the summary first is what a narrow screen wants.
const DETAIL_ASIDE_CLASS =
    'order-2 flex w-full min-w-0 flex-col gap-5 border-t border-primary p-5 @5xl:order-none @5xl:w-[26rem] @5xl:shrink-0 @5xl:self-stretch @5xl:border-t-0 @5xl:border-r'
const DETAIL_MAIN_CLASS = 'order-1 flex min-w-0 flex-1 flex-col px-6 py-5 @5xl:order-none @5xl:px-8'

/**
 * Layout-faithful placeholder shown while a report's base record loads on a cold open (deep link
 * with no list row to seed from). Mirrors `InboxDetailFrame`'s header row + evidence-first
 * two-column container so the page doesn't jump when the real content lands — and so loading
 * reads as "this view, populating" rather than a bare centered spinner.
 */
export function ReportDetailSkeleton(): JSX.Element {
    return (
        <div className={DETAIL_PAGE_CLASS} aria-hidden>
            <div className="flex items-center justify-between gap-3 mb-4">
                <div className="h-8 w-24 rounded bg-fill-highlight-50 animate-pulse" />
                <div className="flex items-center gap-2">
                    <div className="h-8 w-24 rounded bg-fill-highlight-50 animate-pulse" />
                    <div className="h-8 w-20 rounded bg-fill-highlight-50 animate-pulse" />
                </div>
            </div>
            <div className={DETAIL_CONTAINER_CLASS}>
                <div className={DETAIL_ASIDE_CLASS}>
                    {Array.from({ length: 2 }).map((_, i) => (
                        <div key={i} className="flex flex-col gap-2.5">
                            <div className="h-4 w-24 rounded bg-fill-highlight-100 animate-pulse" />
                            <div className="h-16 w-full rounded border border-primary bg-surface-secondary animate-pulse" />
                        </div>
                    ))}
                </div>
                <div className={DETAIL_MAIN_CLASS}>
                    <div className="flex items-center gap-2.5 mb-4 pb-3 border-b border-primary">
                        <div className="h-3.5 w-28 rounded bg-fill-highlight-100 animate-pulse" />
                        <div className="h-4 w-20 rounded bg-fill-highlight-50 animate-pulse" />
                    </div>
                    <div className="flex items-start gap-3 min-w-0">
                        <div className="size-7 shrink-0 mt-0.5 rounded bg-fill-highlight-100 animate-pulse" />
                        <div className="flex flex-col gap-2 min-w-0 flex-1">
                            <div className="h-7 w-2/3 rounded bg-fill-highlight-100 animate-pulse" />
                            <div className="h-3 w-1/2 rounded bg-fill-highlight-50 animate-pulse" />
                        </div>
                    </div>
                    <div className="flex flex-col gap-2.5 mt-6">
                        <div className="h-3 w-full rounded bg-fill-highlight-50 animate-pulse" />
                        <div className="h-3 w-11/12 rounded bg-fill-highlight-50 animate-pulse" />
                        <div className="h-3 w-3/4 rounded bg-fill-highlight-50 animate-pulse" />
                    </div>
                </div>
            </div>
        </div>
    )
}

interface InboxDetailFrameProps {
    report: SignalReport
    /** Content closing the evidence rail, after Activity (e.g. the PR conversation). */
    asideFooter?: ReactNode
    /** The pull request the header's "Open in GitHub" action opens. When it is set, the frame does not show the
     * implement action: "View task" adds nothing next to the pull request, and the runs section still links the task. */
    pullRequest?: ReportPullRequestRef
    /** Whether the report column gets the Summary / Files changed tab bar. Driven by whether the report has
     * a PR (known immediately), not by whether the diff has loaded, so the bar doesn't pop in a beat later
     * and shift the layout. */
    showFilesTab?: boolean
    /** Body of the "Files changed" tab (may be a skeleton while the commit artefact loads). */
    diffSection?: ReactNode
    /** +/- line-count stat shown in the "Files changed" tab label and the report footer. */
    diffStat?: ReactNode
    /** Note that a pull request with the fix is open, placed under the summary's Solution section. */
    pullRequestNote?: ReactNode
}

/**
 * Shared chrome for the Report and Pull request detail bodies. A back link and the actions sit on
 * one row over a bordered container: the evidence rail on the left (Evidence first, then reviewers,
 * runs, activity, and the PR checks and conversation), and the report summary on the right under its
 * own "Report summary" header. The status section collects the report and pull request state. The
 * summary's title stands alone; the priority, the size of the change, and the created/updated times
 * head the "Files changed" tab, where a reviewer weighs the change. The rail can be hidden (a
 * persisted preference) so the report column, and above all the diff, takes the full width.
 * AgentRunDetail keeps its own layout.
 */
export function InboxDetailFrame({
    report,
    asideFooter,
    pullRequest,
    showFilesTab,
    diffSection,
    diffStat,
    pullRequestNote,
}: InboxDetailFrameProps): JSX.Element {
    const reportContextGroup = `inbox_report:${report.id}`
    useAttachedContext([
        { type: 'inbox_report', key: report.id, label: 'Self-driving Inbox Report', dismissGroup: reportContextGroup },
        {
            type: 'instructions',
            hidden: true,
            dismissGroup: reportContextGroup,
            value:
                'The inbox_report item identifies the open Self-driving report. ' +
                'Use inbox-reports-retrieve for report details and inbox-report-artefacts-list for evidence, notes, ' +
                'code references, and task_run links. Read individual artefacts with inbox-report-artefacts-retrieve. ' +
                'Follow task_id and run_id from task_run entries with tasks-retrieve, tasks-runs-retrieve, and ' +
                'tasks-runs-session-logs-retrieve as needed. Load the signals skill for raw contributing signals.',
        },
    ])
    const { searchParams } = useValues(router)
    // A `?back=` internal path (set by surfaces embedding inbox cards, e.g. the customer analytics
    // feed) redirects the back button there instead of the inbox list tab.
    const rawBack = searchParams.back
    const backOverride =
        typeof rawBack === 'string' && rawBack.startsWith('/') && !rawBack.startsWith('//') ? rawBack : null
    const back = backOverride ? { name: inboxReportBackLabel(backOverride), path: backOverride } : undefined
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const quillUi = useSelfDrivingQuillUi()
    const logicProps = { reportId: report.id, report }
    const {
        reportSignals,
        reportSignalsLoading,
        evidenceExpanded,
        priorityExplanation,
        chartPlacements,
        chartsById,
        trailingCharts,
        detailTab,
        reportTaskToOpen,
        implementationDisabledReason,
        reportChecks,
        reportChecksError,
        prioritySaving,
        repositorySaving,
        actionabilitySaving,
        decisionAttributions,
        reportClaimant,
        isClaimedByMe,
        report: currentReport,
        selectedPullRequest,
    } = useValues(inboxReportDetailLogic(logicProps))
    const {
        setDetailTab,
        expandEvidence,
        collapseEvidence,
        updatePriority,
        updateRepository,
        updateActionability,
        selectPullRequest,
    } = useActions(inboxReportDetailLogic(logicProps))
    const { evidenceRailCollapsed } = useValues(inboxDetailLayoutLogic)
    const { tagFilterAvailable } = useValues(inboxFiltersLogic)
    const { toggleEvidenceRail } = useActions(inboxDetailLayoutLogic)
    const { linkImplementReportId } = useValues(inboxSceneLogic)
    const { setLinkImplementReportId } = useActions(inboxSceneLogic)
    // The API returns evidence oldest-first, but a reader wants the most recent signal at the top of
    // the rail rather than after a scroll.
    const signals = [...(reportSignals ?? [])].sort(
        (a, b) => new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime()
    )
    const evidenceCount = reportSignals !== null ? signals.length : report.signal_count
    const hasEvidence = evidenceCount > 0

    const summaryPending =
        report.status === SignalReportStatus.IN_PROGRESS || report.status === SignalReportStatus.CANDIDATE

    // Reading depth on the report body: which supporting sections a reader actually opened.
    const captureSectionToggle = (section: string) => (collapsed: boolean) =>
        captureInboxReportAction({
            report,
            actionType: collapsed ? 'collapse_section' : 'expand_section',
            surface: 'detail_pane',
            extra: { section },
        })

    const displayTitle = displayConventionalCommitTitle(report.title, 'Untitled report')
    // Absolute URL to this report – seeded into the Discuss prompt so the agent can open and read
    // the report directly.
    const reportUrl = `${window.location.origin}${addProjectIdIfMissing(urls.inboxReport('reports', report.id))}`

    const reportActions = useReportDetailActions(report)
    const showCreatePr = canCreateImplementationPr(report)
    const hasImplementButton = !pullRequest && (showCreatePr || !!reportTaskToOpen)
    const implementButton = hasImplementButton ? (
        <ImplementButton
            report={report}
            reportTaskToOpen={reportTaskToOpen}
            implementationDisabledReason={implementationDisabledReason}
            openChoicesFromLink={linkImplementReportId === report.id}
            onChoicesOpenedFromLink={() => setLinkImplementReportId(null)}
        />
    ) : null

    const generatedAt = (
        <span className="flex items-center gap-1 text-xs text-tertiary">
            Generated <TZLabel time={report.created_at} />
        </span>
    )

    const onToggleRail = (): void => {
        toggleEvidenceRail()
        captureSectionToggle('evidence_rail')(!evidenceRailCollapsed)
    }

    const titleHeading = (
        <h1 className="min-w-0 m-0 break-words text-xl font-bold leading-tight tracking-tight">{displayTitle}</h1>
    )

    const activeReport = currentReport ?? report
    const claimPill = (
        <ReportClaimPill
            claimant={reportClaimant}
            isClaimedByMe={isClaimedByMe}
            claimedAt={activeReport.assignee?.claimed_at ?? null}
        />
    )

    // The report body: title, summary, charts, and the rating. On a PR-bearing report it is the
    // "Summary" tab; otherwise it sits under the "Report summary" header.
    // The key observation leads the evidence rail; the supporting tiles belong to the body's Impact section.
    const metricsEnabled = useFeatureFlag('SIGNALS_REPORT_METRICS')
    const monitoringEnabled = useFeatureFlag('SIGNALS_REPORT_MONITORING')
    const notesEnabled = useFeatureFlag('SIGNALS_REPORT_NOTES')
    const primaryMetric = metricsEnabled ? report.metrics?.find((metric) => metric.role === 'primary') : undefined
    const supportingMetrics = metricsEnabled
        ? (report.metrics?.filter((metric) => metric.role !== 'primary') ?? [])
        : []
    const impactMetrics =
        supportingMetrics.length > 0 ? <ReportImpactMetrics reportId={report.id} metrics={supportingMetrics} /> : null
    const hasMeasurements = reportChecks?.some(
        (check) => check.kind === 'metric_threshold' && check.status !== 'cancelled'
    )
    const expectedImpact =
        monitoringEnabled && !summaryPending && (reportChecks === null || reportChecksError || hasMeasurements) ? (
            <ReportExpectedImpact report={report} reportUrl={reportUrl} />
        ) : null
    const planBlock = report.plan ? <ReportPlanBlock reportId={report.id} plan={report.plan} /> : null

    const dataOnlyBanner = report.research_context?.mode === 'data_only' && (
        <LemonBanner type="info">
            This report uses only your PostHog data. Without code access, agents can find problems but can't trace them
            to the underlying code, so findings may be less specific.{' '}
            <Link to={urls.settings('environment-integrations', 'integration-github')}>GitHub access</Link> helps agents
            investigate root causes and pinpoint what to change.
        </LemonBanner>
    )

    const reportBody = (
        <ReportChartsContext.Provider value={chartsById}>
            <div>
                {report.summary ? (
                    <ReportSummaryBody
                        summary={report.summary}
                        chartPlacements={chartPlacements}
                        pullRequestNote={pullRequestNote}
                        impactMetrics={impactMetrics}
                        expectedImpact={expectedImpact}
                        planBlock={planBlock}
                    />
                ) : (
                    <div className="flex flex-col gap-6">
                        <p className={`text-sm text-tertiary m-0${summaryPending ? ' italic' : ''}`}>
                            No summary yet. An agent is still investigating.
                        </p>
                        {pullRequestNote}
                        {impactMetrics}
                        {expectedImpact}
                        {planBlock}
                    </div>
                )}
                {trailingCharts.length > 0 && (
                    <div className="flex flex-col gap-4 mt-5">
                        {trailingCharts.map((chart) => (
                            <ReportChart key={chart.chart_id} chartId={chart.chart_id} />
                        ))}
                    </div>
                )}
            </div>
        </ReportChartsContext.Provider>
    )

    const prMonitoringGuidance = (
        <PrMonitoringGuidance
            report={activeReport}
            pullRequest={pullRequest}
            reportChecks={reportChecks}
            reportChecksError={Boolean(reportChecksError)}
        />
    )

    const summaryColumn = (
        <div className="flex flex-1 flex-col gap-6">
            {dataOnlyBanner}
            <div className="flex flex-col gap-2">
                {titleHeading}
                {tagFilterAvailable && <ReportTagChips report={report} />}
                {claimPill}
            </div>

            {reportBody}
            {prMonitoringGuidance}
            {/* The notes and the rating close out the report body, pinned to the bottom of the column. */}
            <div className="mt-auto">
                {notesEnabled && <ReportNotesSection report={report} />}
                <ReportFeedbackFooter report={report} align="end" />
            </div>
        </div>
    )

    // Above the diff: what is being reviewed and how big it is. The priority sits here rather than on
    // the summary because the diff is where a reviewer weighs the change against its urgency.
    const filesHeader = (
        <header className="flex flex-col gap-2">
            <div className="flex items-start gap-3 min-w-0">
                {report.priority && (
                    <div className="shrink-0 mt-1">
                        <SignalReportPriorityBadge priority={report.priority} explanation={priorityExplanation} />
                    </div>
                )}
                {titleHeading}
            </div>
            {claimPill}
            <div className="flex flex-wrap items-center gap-2 text-xs text-tertiary">
                {diffStat && (
                    <>
                        <span className="flex items-center gap-1.5">
                            <span>Files changed</span>
                            {diffStat}
                        </span>
                        <span aria-hidden>·</span>
                    </>
                )}
                <span className="flex items-center gap-1">
                    Created <TZLabel time={report.created_at} />
                </span>
                <span aria-hidden>·</span>
                <span className="flex items-center gap-1">
                    Last updated <TZLabel time={report.updated_at ?? report.created_at} />
                </span>
            </div>
        </header>
    )

    const isMonitoring = activeReport.status === SignalReportStatus.MONITORING

    const observationSection = primaryMetric && (
        <DetailSection
            icon={<IconTrends />}
            title="Observation"
            collapsible
            onToggleCollapsed={captureSectionToggle('observation')}
        >
            <ReportPrimaryMetric reportId={report.id} metric={primaryMetric} />
        </DetailSection>
    )

    const statusAndEvidence = (
        <>
            <ReportStatusSection
                report={activeReport}
                onPriorityChange={(priority) => {
                    captureInboxReportAction({
                        report,
                        actionType: 'change_priority',
                        surface: 'detail_pane',
                        extra: { new_priority: priority },
                    })
                    updatePriority(priority)
                }}
                prioritySaving={prioritySaving}
                onRepositoryChange={updateRepository}
                repositorySaving={repositorySaving}
                onActionabilityChange={updateActionability}
                actionabilitySaving={actionabilitySaving}
                decisionAttributions={decisionAttributions}
                selectedPullRequestUrl={selectedPullRequest.url}
                onSelectPullRequest={(url) => {
                    captureInboxReportAction({
                        report,
                        actionType: 'select_pull_request',
                        surface: 'detail_pane',
                        extra: { pull_request_count: reportPullRequests(activeReport).length },
                    })
                    selectPullRequest(url)
                }}
                onToggleAgentDecisions={captureSectionToggle('agent_decisions')}
            />
            {isMonitoring && <ReportChecksSection report={report} />}
            {/* The observation leads, then the evidence its claims rest on. */}
            {observationSection}
            {hasEvidence && (
                <DetailSection
                    icon={<IconSearch />}
                    title="Evidence"
                    collapsible
                    onToggleCollapsed={captureSectionToggle('evidence')}
                >
                    {reportSignalsLoading && reportSignals === null ? (
                        <EvidenceSkeleton count={evidenceCount} />
                    ) : (
                        <div className="flex flex-col gap-3">
                            {(evidenceExpanded ? signals : signals.slice(0, 2)).map((signal: SignalNode) => (
                                <SignalCard key={signal.signal_id} signal={signal} />
                            ))}
                            {signals.length > 2 && (
                                <LemonButton
                                    type="tertiary"
                                    size="small"
                                    onClick={evidenceExpanded ? collapseEvidence : expandEvidence}
                                >
                                    {evidenceExpanded ? 'Show less' : 'Show more'}
                                </LemonButton>
                            )}
                            {report.source_suggestion && (
                                <ReportSourceSuggestion report={report} suggestion={report.source_suggestion} />
                            )}
                        </div>
                    )}
                </DetailSection>
            )}
        </>
    )
    const pullRequests = reportPullRequests(activeReport)
    const pullRequestPicker =
        pullRequests.length > 1 ? (
            <LemonSelect
                value={selectedPullRequest.url}
                onChange={(url) => {
                    captureInboxReportAction({
                        report,
                        actionType: 'select_pull_request',
                        surface: 'detail_pane',
                        extra: { pull_request_count: pullRequests.length },
                    })
                    selectPullRequest(url)
                }}
                options={pullRequests.map((pr) => ({
                    value: pr.url,
                    label: `${parsePrUrlParts(pr.url)?.repoSlug}#${parsePrUrlParts(pr.url)?.number} (${pr.state})`,
                }))}
                data-attr="inbox-report-select-pull-request"
            />
        ) : null
    const reviewersAndSpend = (
        <>
            <SuggestedReviewersSection report={report} />
            <FlaggedFeature flag={FEATURE_FLAGS.SELF_DRIVING_USAGE_DISPLAY}>
                <ReportSpendSection reportId={report.id} onToggleCollapsed={captureSectionToggle('usage')} />
            </FlaggedFeature>
        </>
    )
    const detailSections = (
        <>
            {reviewersAndSpend}
            <ReportTasksSection report={report} />
            {!isMonitoring && <ReportChecksSection report={report} />}
            <ReportActivitySection report={report} />
            {asideFooter}
        </>
    )

    // Bound rather than passed as props so a chart can reach the logic by id alone. `ReportChart`
    // building the logic itself would have to pass `report` back in, and kea treats that as a props
    // change on the mounted instance.
    const overviewBody = (
        <BindLogic logic={inboxReportDetailLogic} props={logicProps}>
            <div className={DETAIL_CONTAINER_CLASS}>
                {!evidenceRailCollapsed && (
                    <aside className={DETAIL_ASIDE_CLASS}>
                        {statusAndEvidence}
                        {detailSections}
                    </aside>
                )}

                <main className={DETAIL_MAIN_CLASS}>
                    {showFilesTab ? (
                        <LemonTabs
                            activeKey={detailTab}
                            onChange={setDetailTab}
                            // The tab labels carry 12px of padding above the text. Pull the bar up by that
                            // much so the tab text sits where the "Report summary" header sits, level with
                            // the "Evidence" header in the rail, and the gap below the bar stays the same.
                            className="-mt-3"
                            rightSlotClassName="bg-surface-primary"
                            rightSlot={
                                <span className="flex items-center gap-2.5">
                                    <SignalReportBillingBadge report={report} />
                                    {generatedAt}
                                </span>
                            }
                            tabs={[
                                { key: 'summary', label: 'Summary', content: summaryColumn },
                                {
                                    key: 'files',
                                    label: (
                                        <span className="flex items-center gap-1.5">
                                            <span>Files changed</span>
                                            {diffStat}
                                        </span>
                                    ),
                                    // `LemonTabs` renders only the active tab, so the rating row repeats after
                                    // the diff: reviewing the code and stopping there must still leave a way
                                    // to rate the report. Both rows read the same report-keyed logic.
                                    content: (
                                        <div className="flex flex-col gap-5">
                                            {filesHeader}
                                            {diffSection}
                                            <ReportFeedbackFooter report={report} align="end" />
                                        </div>
                                    ),
                                },
                            ]}
                        />
                    ) : (
                        <>
                            <div className="mb-4 flex flex-wrap items-center gap-2.5 border-b border-primary pb-3">
                                <span className="text-sm font-semibold">Report summary</span>
                                <SignalReportBillingBadge report={report} />
                                <span className="flex-1" />
                                {generatedAt}
                            </div>
                            {summaryColumn}
                        </>
                    )}
                </main>
            </div>
        </BindLogic>
    )

    const toolbar = {
        report,
        reportUrl,
        pullRequest,
        implementAction: implementButton,
        reportActions,
        evidenceRailCollapsed,
        onToggleEvidenceRail: onToggleRail,
        backOverride: back,
    }
    if (quillUi) {
        const bound = (content: ReactNode): JSX.Element => (
            <BindLogic logic={inboxReportDetailLogic} props={logicProps}>
                {content}
            </BindLogic>
        )
        const reportDetails = (
            <>
                {reviewersAndSpend}
                <ReportTasksSection report={report} />
            </>
        )
        const hasExecuteStage = availableReportStages(activeReport).includes('execute')
        return (
            <QuillReportDetail
                report={report}
                title={displayTitle}
                backUrl={backOverride ?? urls.inbox('reports')}
                backLabel={back?.name ?? 'Inbox'}
                actions={reportActions}
                notesEnabled={notesEnabled}
                banner={dataOnlyBanner}
                specDetails={bound(
                    <>
                        {observationSection}
                        <QuillReportFullReportLine
                            report={report}
                            generatedAt={generatedAt}
                            onToggleCollapsed={captureSectionToggle('full_report')}
                        >
                            {reportBody}
                        </QuillReportFullReportLine>
                        <QuillReportAgentDecisionsLine
                            report={activeReport}
                            decisionAttributions={decisionAttributions}
                            onRepositoryChange={updateRepository}
                            repositorySaving={repositorySaving}
                            onActionabilityChange={updateActionability}
                            actionabilitySaving={actionabilitySaving}
                            onToggleCollapsed={captureSectionToggle('agent_decisions')}
                        />
                        {!hasExecuteStage && reportDetails}
                    </>
                )}
                executeNote={
                    report.tracker_issue_url || report.tracker_issue_error ? (
                        <TrackerIssueNote report={report} />
                    ) : undefined
                }
                executeDetails={bound(
                    <>
                        {prMonitoringGuidance}
                        {pullRequestPicker}
                        {reportDetails}
                        {showFilesTab && (
                            <QuillReportFilesChangedLine
                                diffStat={diffStat}
                                onToggleCollapsed={(collapsed) => {
                                    captureSectionToggle('files_changed')(collapsed)
                                    // The flag-off page sends this when its Files changed tab opens.
                                    if (!collapsed) {
                                        captureInboxReportAction({
                                            report,
                                            actionType: 'view_diff',
                                            surface: 'detail_pane',
                                        })
                                    }
                                }}
                            >
                                {diffSection}
                            </QuillReportFilesChangedLine>
                        )}
                        {asideFooter}
                    </>
                )}
                measureDetails={bound(<ReportChecksSection report={report} />)}
                activityDetails={bound(<ReportActivitySection report={report} />)}
            />
        )
    }

    return todayRailNav ? (
        <>
            <QuillReportDetailHeader {...toolbar} name={displayTitle} />
            <div className={`${DETAIL_PAGE_CLASS} pt-4`}>{overviewBody}</div>
        </>
    ) : (
        <div className={DETAIL_PAGE_CLASS}>
            <ReportDetailToolbar {...toolbar} />
            {overviewBody}
        </div>
    )
}

/**
 * Unified report detail for Pull requests / Reports / Not actionable. The "Open in GitHub" action
 * surfaces only when the report has a shipped implementation PR; otherwise it reads as a plain
 * report. Runs keep their own `AgentRunDetail`.
 */
export function ReportDetail({ report }: { report: SignalReport }): JSX.Element {
    const logic = inboxReportDetailLogic({ reportId: report.id, report })
    const { latestCommitArtefact, reportArtefacts, selectedPullRequest } = useValues(logic)

    const prUrl = safeHttpUrl(selectedPullRequest.url)
    const prRef = prUrl ? parsePrUrlParts(prUrl) : null
    const hasPr = !!(prRef && prUrl)
    // A tracker-issue failure has to show even on a report whose run never reached a pull request:
    // that is exactly the case an audit has to find.
    const hasTrackerNote = !!(report.tracker_issue_url || report.tracker_issue_error)

    // The branch to diff comes from the latest "Commit pushed" artefact; the diff needs the repo + branch
    // it carries. A PR-bearing report gets the tab bar right away off `hasPr` (immediate) rather than the
    // artefact (a beat later), with skeletons in the tab label and body until the artefact loads.
    const commit = latestCommitArtefact ? (latestCommitArtefact.content as CommitContent) : null
    const linkedPr = report.pull_requests?.find((pr) => pr.url === prUrl)
    const canDiff =
        !!(commit?.repository && commit?.branch) &&
        (!linkedPr ||
            (linkedPr.attached_by?.task_id != null &&
                linkedPr.attached_by.task_id === latestCommitArtefact?.task_id &&
                commit.repository.toLowerCase() === prRef?.repoSlug.toLowerCase() &&
                report.pull_requests?.filter(
                    (pr) =>
                        pr.attached_by?.task_id === linkedPr.attached_by?.task_id &&
                        parsePrUrlParts(pr.url)?.repoSlug.toLowerCase() === prRef?.repoSlug.toLowerCase()
                ).length === 1))
    const artefactsLoaded = reportArtefacts !== null

    return (
        <InboxDetailFrame
            report={report}
            showFilesTab={hasPr || canDiff}
            diffSection={
                canDiff && commit ? (
                    <PullRequestFilesChanged report={report} commit={commit} />
                ) : hasPr ? (
                    artefactsLoaded && prUrl ? (
                        <LemonButton to={prFilesUrl(prUrl)} targetBlank>
                            View this PR's files in GitHub
                        </LemonButton>
                    ) : (
                        <PullRequestDiffPending artefactsLoaded={artefactsLoaded} />
                    )
                ) : undefined
            }
            diffStat={
                canDiff && commit ? (
                    <PullRequestDiffStat report={report} commit={commit} />
                ) : hasPr && !artefactsLoaded ? (
                    <PullRequestDiffStatSkeleton />
                ) : undefined
            }
            pullRequest={prRef && prUrl ? { prUrl, prRef } : undefined}
            pullRequestNote={
                prRef && prUrl ? (
                    <div className="flex flex-wrap items-center gap-3" data-attr="inbox-report-solution-pr-note">
                        <span className="text-sm text-secondary">
                            Linked pull request:{' '}
                            <span className="font-mono">
                                {prRef.repoSlug}#{prRef.number}
                            </span>
                        </span>
                        <OpenPullRequestButton report={report} pullRequest={{ prUrl, prRef }} />
                        <TrackerIssueNote report={report} />
                    </div>
                ) : hasTrackerNote ? (
                    <div className="flex flex-wrap items-center gap-3" data-attr="inbox-report-solution-pr-note">
                        <TrackerIssueNote report={report} />
                    </div>
                ) : undefined
            }
            // CI checks and the PR conversation close the evidence rail, under Activity, so they do not
            // push the reviewers down. Both drop themselves when there's nothing to show.
            asideFooter={
                hasPr ? (
                    <>
                        <PrChecksSection report={report} />
                        <PrCommentsSection report={report} />
                    </>
                ) : undefined
            }
        />
    )
}
