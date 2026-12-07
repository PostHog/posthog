import { useActions, useValues } from 'kea'

import {
    Button,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { IconTuning } from 'lib/lemon-ui/icons'

import {
    type TicketColumnsMenuProps,
    isTicketColumnMandatory,
    ticketColumnLabel,
    ticketColumnsMenuState,
} from './ticketColumns'
import { ticketColumnsLogic } from './ticketColumnsLogic'

export function QuillTicketColumnsMenu({ aiEnabled, embedded = false }: TicketColumnsMenuProps): JSX.Element {
    const { visibleColumns } = useValues(ticketColumnsLogic)
    const { toggleColumn, setVisibleColumns } = useActions(ticketColumnsLogic)
    const { offerable, shownCount, allShown } = ticketColumnsMenuState(visibleColumns, { aiEnabled, embedded })
    const label = allShown ? 'Columns' : `Show ${shownCount} of ${offerable.length} columns`

    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button
                        size="icon-sm"
                        aria-label={label}
                        tooltip={label}
                        data-attr="support-tickets-column-selector"
                    />
                }
            >
                <IconTuning />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="min-w-48">
                {offerable.map((key) => {
                    const mandatory = isTicketColumnMandatory(key)
                    return (
                        <DropdownMenuCheckboxItem
                            key={key}
                            checked={mandatory || visibleColumns.includes(key)}
                            onCheckedChange={() => toggleColumn(key)}
                            disabledReason={mandatory ? 'This column identifies the ticket' : undefined}
                        >
                            {ticketColumnLabel(key)}
                        </DropdownMenuCheckboxItem>
                    )
                })}
                <DropdownMenuSeparator />
                <DropdownMenuItem
                    disabledReason={allShown ? 'Every column is already shown' : undefined}
                    onClick={() => setVisibleColumns(offerable)}
                >
                    Show all columns
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
