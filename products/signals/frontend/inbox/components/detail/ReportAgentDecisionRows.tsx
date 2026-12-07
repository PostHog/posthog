import type { LemonSelectOptionLeaf } from 'lib/lemon-ui/LemonSelect'

import { ACTIONABILITY_LABEL } from '../../filterOptions'
import { SignalReport, SignalReportActionability } from '../../types'
import type { ReportActionabilityChange, ReportDecisionAttributions } from '../../utils/reportDecisions'
import { ReportDecisionRow } from './ReportDecisionRow'
import { reportActionabilityLabel } from './reportDetailLines'
import { ReportRepositoryDecisionRow } from './ReportRepositoryDecisionRow'

const ACTIONABILITY_OPTIONS: LemonSelectOptionLeaf<SignalReportActionability>[] = Object.entries(
    ACTIONABILITY_LABEL
).map(([actionability, label]) => ({ value: actionability as SignalReportActionability, label }))

type AlreadyAddressedValue = 'true' | 'false'

const ALREADY_ADDRESSED_LABEL: Record<AlreadyAddressedValue, string> = { true: 'Yes', false: 'No' }

const ALREADY_ADDRESSED_OPTIONS: LemonSelectOptionLeaf<AlreadyAddressedValue>[] = [
    { value: 'false', label: ALREADY_ADDRESSED_LABEL.false },
    { value: 'true', label: ALREADY_ADDRESSED_LABEL.true },
]

function alreadyAddressedLabel(value: string): string {
    return ALREADY_ADDRESSED_LABEL[value as AlreadyAddressedValue] ?? value
}

/** The editable rows of the agent's decisions: repository, actionability, and already addressed. */
export function ReportAgentDecisionRows({
    report,
    decisionAttributions,
    onRepositoryChange,
    repositorySaving,
    onActionabilityChange,
    actionabilitySaving,
}: {
    report: SignalReport
    /** Null before the report's detail loads. */
    decisionAttributions: ReportDecisionAttributions | null
    onRepositoryChange?: (repository: string) => void
    repositorySaving: boolean
    onActionabilityChange?: (change: ReportActionabilityChange) => void
    actionabilitySaving: boolean
}): JSX.Element {
    return (
        <>
            {report.repo_slug && (
                <ReportRepositoryDecisionRow
                    repository={report.repo_slug}
                    attribution={decisionAttributions?.repository ?? null}
                    onChange={onRepositoryChange}
                    saving={repositorySaving}
                />
            )}
            {report.actionability && (
                <ReportDecisionRow<SignalReportActionability>
                    label="Actionability"
                    value={report.actionability}
                    attribution={decisionAttributions?.actionability ?? null}
                    options={ACTIONABILITY_OPTIONS}
                    onChange={
                        onActionabilityChange ? (actionability) => onActionabilityChange({ actionability }) : undefined
                    }
                    saving={actionabilitySaving}
                    formatValue={reportActionabilityLabel}
                    data-attr="report-actionability-select"
                />
            )}
            {typeof report.already_addressed === 'boolean' && (
                <ReportDecisionRow<AlreadyAddressedValue>
                    label="Already addressed"
                    value={report.already_addressed ? 'true' : 'false'}
                    attribution={decisionAttributions?.already_addressed ?? null}
                    options={ALREADY_ADDRESSED_OPTIONS}
                    onChange={
                        onActionabilityChange
                            ? (value) => onActionabilityChange({ alreadyAddressed: value === 'true' })
                            : undefined
                    }
                    saving={actionabilitySaving}
                    formatValue={alreadyAddressedLabel}
                    data-attr="report-already-addressed-select"
                />
            )}
        </>
    )
}
