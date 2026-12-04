import { useActions } from 'kea'

import { Button, Chip, ChipClose } from '@posthog/quill'

import { supportTicketsSceneLogic } from '../../scenes/tickets/supportTicketsSceneLogic'
import { useAppliedTicketFilters, useRemoveAppliedTicketFilter } from './appliedTicketFilters'
import { AssigneeFilterChipLabel } from './AssigneeFilterChipLabel'

export function QuillTicketAppliedFilters(): JSX.Element | null {
    const chips = useAppliedTicketFilters()
    const onRemove = useRemoveAppliedTicketFilter()
    const { resetFilters } = useActions(supportTicketsSceneLogic)

    if (chips.length === 0) {
        return null
    }
    return (
        <div className="flex flex-wrap items-center gap-1">
            {chips.map((chip) => {
                const label = chip.kind === 'assignee' ? <AssigneeFilterChipLabel entry={chip.entry} /> : chip.label
                return (
                    <Chip key={chip.key} data-attr="ticket-applied-filter">
                        {label}
                        <ChipClose
                            aria-label={chip.kind === 'assignee' ? 'Remove assignee filter' : `Remove ${chip.label}`}
                            onClick={() => onRemove(chip)}
                        />
                    </Chip>
                )
            })}
            <Button variant="link-muted" size="sm" onClick={resetFilters} data-attr="clear-ticket-filters">
                Clear all
            </Button>
        </div>
    )
}
