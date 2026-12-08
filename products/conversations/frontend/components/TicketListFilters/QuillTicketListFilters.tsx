import { useActions, useMountedLogic, useValues } from 'kea'

import { IconRefresh, IconSearch } from '@posthog/icons'
import {
    Button,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    InputGroupText,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { QuillDateRangeButton } from 'lib/components/DateFilter/QuillDateRangeButton'
import { cn } from 'lib/utils/css-classes'
import { pluralize } from 'lib/utils/strings'

import { QuillTicketColumnsMenu } from '../../scenes/tickets/QuillTicketColumnsMenu'
import { supportTicketsSceneLogic } from '../../scenes/tickets/supportTicketsSceneLogic'
import { QuillSavedViewsMenu } from '../SavedViews/QuillSavedViewsMenu'
import { QuillTicketAppliedFilters } from '../TicketAppliedFilters/QuillTicketAppliedFilters'
import { QuillTicketFilterMenu } from '../TicketFiltersDropdown/QuillTicketFilterMenu'
import type { TicketListFiltersProps } from './TicketListFilters'

export function QuillTicketListFilters({ embedded = false }: TicketListFiltersProps): JSX.Element {
    const logic = useMountedLogic(supportTicketsSceneLogic)
    const { searchQuery, ticketsLoading, totalCount, hasActiveFilters, aiEnabled, dateFrom, dateTo } = useValues(logic)
    const { setSearchQuery, loadTickets, setDateRange } = useActions(logic)

    return (
        <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                    <InputGroup size="sm" className="w-72 max-w-full">
                        <InputGroupAddon align="inline-start">
                            <InputGroupText>
                                <IconSearch />
                            </InputGroupText>
                        </InputGroupAddon>
                        <InputGroupInput
                            type="search"
                            aria-label="Search tickets"
                            placeholder="Search by ticket #, name, email, or message"
                            value={searchQuery}
                            onChange={(event: React.ChangeEvent<HTMLInputElement>) =>
                                setSearchQuery(event.target.value)
                            }
                            // Matches MAX_SEARCH_LENGTH in ticket_filters.py: the backend ignores
                            // longer searches and rejects saving them in a view.
                            maxLength={200}
                        />
                    </InputGroup>
                    <QuillTicketFilterMenu />
                    <QuillDateRangeButton
                        dateRange={{ date_from: dateFrom, date_to: dateTo }}
                        onChange={(range) => setDateRange(range.date_from ?? null, range.date_to ?? null)}
                    />
                    <QuillSavedViewsMenu id="SupportTicketsScene" />
                </div>
                <div className="flex items-center gap-1">
                    <Tooltip>
                        <TooltipTrigger
                            render={
                                <Text
                                    size="sm"
                                    variant="muted"
                                    render={<span />}
                                    className={cn('whitespace-nowrap', ticketsLoading && 'opacity-50')}
                                    aria-live="polite"
                                />
                            }
                        >
                            {ticketsLoading && totalCount === 0 ? null : pluralize(totalCount, 'ticket')}
                        </TooltipTrigger>
                        <TooltipContent>
                            {hasActiveFilters || searchQuery
                                ? 'Tickets matching the current filters, search, and view, not the total across all tickets'
                                : 'Tickets in the current view'}
                        </TooltipContent>
                    </Tooltip>
                    <Button
                        size="icon-sm"
                        aria-label="Refresh"
                        tooltip="Refresh"
                        loading={ticketsLoading}
                        onClick={() => loadTickets()}
                        data-attr="refresh-tickets"
                    >
                        <IconRefresh />
                    </Button>
                    <QuillTicketColumnsMenu aiEnabled={aiEnabled} embedded={embedded} />
                </div>
            </div>
            <QuillTicketAppliedFilters />
        </div>
    )
}
