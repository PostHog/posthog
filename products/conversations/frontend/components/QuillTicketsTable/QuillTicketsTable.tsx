import { useActions, useMountedLogic, useValues } from 'kea'
import { combineUrl, router } from 'kea-router'
import { useCallback, useMemo } from 'react'

import {
    Button,
    Card,
    DataTable,
    type DataTableProps,
    Empty,
    EmptyContent,
    EmptyHeader,
    EmptyTitle,
    cn,
} from '@posthog/quill'

import { QuillTablePagination } from 'lib/components/QuillTablePagination/QuillTablePagination'
import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { urls } from 'scenes/urls'

import { quillTicketColumns } from '../../scenes/tickets/quillTicketColumns'
import { SUPPORT_TICKETS_PAGE_SIZE, supportTicketsSceneLogic } from '../../scenes/tickets/supportTicketsSceneLogic'
import { shownTicketColumns } from '../../scenes/tickets/ticketColumns'
import { ticketColumnsLogic } from '../../scenes/tickets/ticketColumnsLogic'
import type { Ticket } from '../../types'
import { QuillTicketBulkBar } from '../QuillTicketBulkBar/QuillTicketBulkBar'

type TicketTableProps = DataTableProps<Ticket, unknown>
type SortingState = NonNullable<TicketTableProps['sorting']>
type RowSelectionState = NonNullable<TicketTableProps['rowSelection']>

const getTicketId = (ticket: Ticket): string => ticket.id

/** The tickets list under the new navigation: fixed-height rows, server-side sort and pages, and a floating bulk bar. */
export function QuillTicketsTable(): JSX.Element {
    const logic = useMountedLogic(supportTicketsSceneLogic)
    const {
        tickets,
        ticketsLoading,
        ticketsLoaded,
        currentPage,
        totalCount,
        sorting,
        selectedTicketIds,
        searchQuery,
        hasActiveFilters,
        aiEnabled,
    } = useValues(logic)
    const { setCurrentPage, setSorting, setSelectedTicketIds, clearFiltersKeepingSearch } = useActions(logic)
    const { visibleColumns } = useValues(ticketColumnsLogic)
    const { push } = useActions(router)
    const { searchParams } = useValues(router)

    // The list's query string rides along, so the ticket's back arrow returns to this exact view.
    const columns = useMemo(() => {
        const ticketUrl = (ticket: Ticket): string =>
            combineUrl(urls.supportTicketDetail(ticket.ticket_number), searchParams).url
        const definitions = quillTicketColumns(ticketUrl)
        return {
            ticketUrl,
            list: shownTicketColumns(visibleColumns, { aiEnabled, embedded: false }).map((key) => definitions[key]),
        }
    }, [visibleColumns, aiEnabled, searchParams])

    const openTicket = useCallback(
        (ticket: Ticket, event: React.MouseEvent | React.KeyboardEvent): void => {
            const url = columns.ticketUrl(ticket)
            if (event.metaKey || event.ctrlKey) {
                newInternalTab(url)
            } else {
                push(url)
            }
        },
        [columns, push]
    )
    const openTicketInNewTab = useCallback(
        (ticket: Ticket): void => newInternalTab(columns.ticketUrl(ticket)),
        [columns]
    )

    const rowSelection = useMemo<RowSelectionState>(
        () => Object.fromEntries(selectedTicketIds.map((id) => [id, true])),
        [selectedTicketIds]
    )
    const tableSorting: SortingState = sorting ? [{ id: sorting.columnKey, desc: sorting.order === -1 }] : []
    // The list always has a sort, so the third click on a header flips it rather than clearing it.
    const onSortingChange = ([next]: SortingState): void =>
        setSorting(
            next
                ? { columnKey: next.id, order: next.desc ? -1 : 1 }
                : sorting && { columnKey: sorting.columnKey, order: sorting.order === -1 ? 1 : -1 }
        )

    if (ticketsLoading && !ticketsLoaded) {
        return (
            <Card size="sm" flush>
                <QuillTableSkeleton label="Loading tickets" />
            </Card>
        )
    }

    return (
        <>
            <Card size="sm" flush className="pt-0">
                <div className={cn('transition-opacity', ticketsLoading && 'opacity-60')} aria-busy={ticketsLoading}>
                    <DataTable
                        columns={columns.list}
                        data={tickets}
                        fullWidth
                        size="sm"
                        getRowId={getTicketId}
                        selectable
                        rowSelection={rowSelection}
                        onRowSelectionChange={(next) =>
                            setSelectedTicketIds(Object.keys(next).filter((id) => next[id]))
                        }
                        rowSelectionLabel={(ticket) => `Select ticket ${ticket.ticket_number}`}
                        onRowClick={openTicket}
                        onRowAuxClick={openTicketInNewTab}
                        sorting={tableSorting}
                        onSortingChange={onSortingChange}
                        empty={
                            <Empty>
                                <EmptyHeader>
                                    <EmptyTitle>
                                        {searchQuery && hasActiveFilters
                                            ? 'No tickets match your search with these filters'
                                            : 'No tickets'}
                                    </EmptyTitle>
                                </EmptyHeader>
                                {searchQuery && hasActiveFilters && (
                                    <EmptyContent>
                                        <Button variant="outline" onClick={() => clearFiltersKeepingSearch()}>
                                            Search without filters
                                        </Button>
                                    </EmptyContent>
                                )}
                            </Empty>
                        }
                    />
                </div>
                {totalCount > SUPPORT_TICKETS_PAGE_SIZE && (
                    <QuillTablePagination
                        currentPage={currentPage}
                        pageCount={Math.ceil(totalCount / SUPPORT_TICKETS_PAGE_SIZE)}
                        pageSize={SUPPORT_TICKETS_PAGE_SIZE}
                        total={totalCount}
                        onPageChange={setCurrentPage}
                    />
                )}
            </Card>
            <QuillTicketBulkBar />
        </>
    )
}
