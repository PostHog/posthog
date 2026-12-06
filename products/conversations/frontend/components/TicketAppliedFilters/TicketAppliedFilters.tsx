import { LemonSnack } from '@posthog/lemon-ui'

import { useAppliedTicketFilters, useRemoveAppliedTicketFilter } from './appliedTicketFilters'
import { AssigneeFilterChipLabel } from './AssigneeFilterChipLabel'

export function TicketAppliedFilters(): JSX.Element | null {
    const removeFilter = useRemoveAppliedTicketFilter()
    const chips = useAppliedTicketFilters()

    if (chips.length === 0) {
        return null
    }

    return (
        <div className="flex flex-wrap items-center gap-1">
            {chips.map((chip) => (
                <LemonSnack
                    key={chip.key}
                    onClose={() => removeFilter(chip)}
                    data-attr="ticket-applied-filter"
                    title={chip.kind === 'assignee' ? undefined : chip.label}
                >
                    {chip.kind === 'assignee' ? <AssigneeFilterChipLabel entry={chip.entry} /> : chip.label}
                </LemonSnack>
            ))}
        </div>
    )
}
