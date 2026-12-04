import { IconInfo } from '@posthog/icons'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { SignalReport } from '../../types'
import type { ReportActionabilityChange, ReportDecisionAttributions } from '../../utils/reportDecisions'
import { DetailSection } from './DetailSection'
import { ReportAgentDecisionRows } from './ReportAgentDecisionRows'
import { hasReportAgentDecisions, reportAgentDecisionValues } from './reportDetailLines'

/** The agent's decisions as a closed line that lists them. The flag-off page shows them in the Status section. */
export function QuillReportAgentDecisionsLine({
    report,
    decisionAttributions,
    onRepositoryChange,
    repositorySaving,
    onActionabilityChange,
    actionabilitySaving,
    onToggleCollapsed,
}: {
    report: SignalReport
    decisionAttributions: ReportDecisionAttributions | null
    onRepositoryChange: (repository: string) => void
    repositorySaving: boolean
    onActionabilityChange: (change: ReportActionabilityChange) => void
    actionabilitySaving: boolean
    onToggleCollapsed: (collapsed: boolean) => void
}): JSX.Element | null {
    const editableDecisions = useFeatureFlag('INBOX_REPORT_EDITABLE_DECISIONS')
    if (!editableDecisions || !hasReportAgentDecisions(report)) {
        return null
    }
    return (
        <DetailSection
            icon={<IconInfo />}
            title="Agent decisions"
            line={{ text: reportAgentDecisionValues(report).join(' · ') }}
            collapsible
            defaultCollapsed
            onToggleCollapsed={onToggleCollapsed}
        >
            <dl className="m-0 flex flex-col gap-2" data-attr="report-agent-decisions">
                <ReportAgentDecisionRows
                    report={report}
                    decisionAttributions={decisionAttributions}
                    onRepositoryChange={onRepositoryChange}
                    repositorySaving={repositorySaving}
                    onActionabilityChange={onActionabilityChange}
                    actionabilitySaving={actionabilitySaving}
                />
            </dl>
        </DetailSection>
    )
}
