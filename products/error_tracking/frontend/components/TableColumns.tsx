import { useActions, useValues } from 'kea'

import { IconMinus } from '@posthog/icons'
import { LemonCheckbox } from '@posthog/lemon-ui'

import { ErrorTrackingCorrelatedIssue, ErrorTrackingIssue } from '~/queries/schema/schema-general'

import { bulkSelectLogic } from '../logics/bulkSelectLogic'
import { IssueListIssue } from './IssueListIssue'

export const IssueListTitleHeader = ({
    results,
}: {
    results: (ErrorTrackingIssue | ErrorTrackingCorrelatedIssue)[]
}): JSX.Element => {
    const { selectedIssueIds } = useValues(bulkSelectLogic)
    const { setSelectedIssueIds } = useActions(bulkSelectLogic)
    const allSelected = results.length == selectedIssueIds.length && selectedIssueIds.length > 0

    return (
        <div className="flex gap-3 items-center -ml-1">
            <LemonCheckbox
                checked={allSelected}
                onChange={() => (allSelected ? setSelectedIssueIds([]) : setSelectedIssueIds(results.map((r) => r.id)))}
            />
            <span>Issue</span>
        </div>
    )
}

/** Resolve which issue IDs should be toggled, supporting shift-click range selection. */
function getShiftClickIds(
    results: { id: string }[],
    recordIndex: number,
    recordId: string,
    shiftKeyHeld: boolean,
    previouslyCheckedRecordIndex: number | null
): string[] {
    if (!shiftKeyHeld || previouslyCheckedRecordIndex === null) {
        return [recordId]
    }
    const start = Math.min(previouslyCheckedRecordIndex, recordIndex)
    const end = Math.max(previouslyCheckedRecordIndex, recordIndex) + 1
    return results.slice(start, end).map((r) => r.id)
}

export const IssueListTitleColumn = (props: {
    results: (ErrorTrackingIssue | ErrorTrackingCorrelatedIssue)[]
    record: unknown
    recordIndex: number
}): JSX.Element => {
    const record = props.record as ErrorTrackingIssue
    const { recordIndex, results } = props
    const { selectedIssueIds, shiftKeyHeld, previouslyCheckedRecordIndex } = useValues(bulkSelectLogic)
    const { setSelectedIssueIds, setPreviouslyCheckedRecordIndex } = useActions(bulkSelectLogic)
    const checked = selectedIssueIds.includes(record.id)

    const handleSelectionChange = (newValue: boolean): void => {
        const idsToToggle = getShiftClickIds(
            results,
            recordIndex,
            record.id,
            shiftKeyHeld,
            previouslyCheckedRecordIndex
        )
        setPreviouslyCheckedRecordIndex(recordIndex)
        setSelectedIssueIds(
            newValue
                ? [...new Set([...selectedIssueIds, ...idsToToggle])]
                : selectedIssueIds.filter((id) => !idsToToggle.includes(id))
        )
    }

    return (
        <div className="flex items-start gap-x-2 group my-1 [--line-height:1.3rem] -ml-2">
            <LemonCheckbox className="h-(--line-height) mx-1" checked={checked} onChange={handleSelectionChange} />
            <IssueListIssue record={record} />
        </div>
    )
}

export const CustomSeparator = (): JSX.Element => <IconMinus className="text-quaternary rotate-90" />
