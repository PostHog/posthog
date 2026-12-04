import { BindLogic, BuiltLogic, LogicWrapper, useValues } from 'kea'
import { useCallback, useMemo } from 'react'

import { DataTable, cn } from '@posthog/quill'

import { useAttachedLogic } from 'lib/logic/scenes/useAttachedLogic'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { DataTableRow, dataTableLogic } from '~/queries/nodes/DataTable/dataTableLogic'
import { DataTableNode, EventsQuery } from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'

import { buildEventsColumns, eventColumnIndexes, eventsRowClassName } from './quillEventsColumns'
import { QuillEventsTableEmpty } from './QuillEventsTableEmpty'
import { QuillEventsTableFooter } from './QuillEventsTableFooter'
import { quillEventsTableLogicProps } from './quillEventsTableProps'
import { QuillEventsToolbar } from './QuillEventsToolbar'

export interface QuillEventsTableProps {
    uniqueKey: string
    query: DataTableNode & { source: EventsQuery }
    setQuery: (query: DataTableNode) => void
    context: QueryContext<DataTableNode>
    attachTo?: BuiltLogic | LogicWrapper
}

const NO_ROWS: DataTableRow[] = []

export function QuillEventsTable({
    uniqueKey,
    query,
    setQuery,
    context,
    attachTo,
}: QuillEventsTableProps): JSX.Element {
    const { insightProps, dataNodeLogicProps, dataTableLogicProps } = quillEventsTableLogicProps(
        uniqueKey,
        query,
        context
    )
    const { responseLoading, nextDataLoading, newDataLoading } = useValues(dataNodeLogic(dataNodeLogicProps))
    const { dataTableRows, columnsInResponse, columnsInQuery, queryWithDefaults, sourceFeatures } = useValues(
        dataTableLogic(dataTableLogicProps)
    )
    useAttachedLogic(dataNodeLogic(dataNodeLogicProps), attachTo)
    useAttachedLogic(dataTableLogic(dataTableLogicProps), attachTo)

    const rows = dataTableRows ?? NO_ROWS
    const allColumns = columnsInResponse ?? columnsInQuery
    const { actionsEventIndex, exceptionEventIndex } = eventColumnIndexes(
        columnsInResponse,
        sourceFeatures,
        queryWithDefaults.showActions
    )
    const loading = responseLoading && !nextDataLoading && !newDataLoading

    const columns = useMemo(
        () => buildEventsColumns({ allColumns, query, setQuery, context, rowCount: rows.length, actionsEventIndex }),
        [allColumns, query, setQuery, context, rows.length, actionsEventIndex]
    )
    const getRowClassName = useCallback(
        (row: DataTableRow) => eventsRowClassName(row, exceptionEventIndex),
        [exceptionEventIndex]
    )

    return (
        <BindLogic logic={dataTableLogic} props={dataTableLogicProps}>
            <BindLogic logic={dataNodeLogic} props={dataNodeLogicProps}>
                <QuillSurfaceContext.Provider value={true}>
                    <section className="flex flex-col gap-2" aria-label="Events" data-quill>
                        <QuillEventsToolbar query={query} setQuery={setQuery} context={context} />
                        {/* The actions column is empty until a row is hovered, so it shows its divider only while rows scroll under it. */}
                        <div
                            aria-busy={loading}
                            className={cn(
                                '[&_[data-sticky=right]]:border-l-transparent [&_[data-scroll-right]_[data-sticky=right]]:border-l-[var(--border)]',
                                loading && rows.length > 0 && 'opacity-60'
                            )}
                        >
                            <DataTable
                                columns={columns}
                                data={rows}
                                fullWidth
                                size="sm"
                                rowClassName={getRowClassName}
                                empty={
                                    <QuillEventsTableEmpty
                                        loading={loading}
                                        query={query}
                                        context={context}
                                        insightProps={insightProps}
                                    />
                                }
                            />
                        </div>
                        {rows.length > 0 && <QuillEventsTableFooter />}
                    </section>
                </QuillSurfaceContext.Provider>
            </BindLogic>
        </BindLogic>
    )
}
