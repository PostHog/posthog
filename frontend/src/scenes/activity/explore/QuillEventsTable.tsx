import type { ColumnDef } from '@tanstack/react-table'
import { BindLogic, BuiltLogic, LogicWrapper, useActions, useValues } from 'kea'
import { useCallback, useMemo } from 'react'

import { Button, DataTable, Text, cn } from '@posthog/quill'

import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'
import { dayjs } from 'lib/dayjs'
import { useAttachedLogic } from 'lib/logic/scenes/useAttachedLogic'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { isURL } from 'lib/utils/url'
import { InsightEmptyState, InsightErrorState } from 'scenes/insights/EmptyStates'

import { DataNodeLogicProps, dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { buildSampleTable } from '~/queries/nodes/DataTable/buildSampleTable'
import { DataTableLogicProps, DataTableRow, dataTableLogic } from '~/queries/nodes/DataTable/dataTableLogic'
import { QueryFeature } from '~/queries/nodes/DataTable/queryFeatures'
import { renderColumn } from '~/queries/nodes/DataTable/renderColumn'
import { renderColumnMeta } from '~/queries/nodes/DataTable/renderColumnMeta'
import { insightVizDataNodeKey } from '~/queries/nodes/InsightViz/insightVizKeys'
import { DataTableNode, EventsQuery } from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'
import { EventType, InsightLogicProps } from '~/types'

import { QuillEventRowActions } from './QuillEventRowActions'
import { QuillEventsToolbar } from './QuillEventsToolbar'
import { QuillEventUrlCell } from './QuillEventUrlCell'

export interface QuillEventsTableProps {
    uniqueKey: string
    query: DataTableNode & { source: EventsQuery }
    setQuery: (query: DataTableNode) => void
    context: QueryContext<DataTableNode>
    attachTo?: BuiltLogic | LogicWrapper
}

const NO_ROWS: DataTableRow[] = []

/**
 * The events explorer on quill. It derives its logic keys the way the query `DataTable` does for this `uniqueKey`, so
 * saved queries, column changes and exports keep working.
 */
export function QuillEventsTable({
    uniqueKey,
    query,
    setQuery,
    context,
    attachTo,
}: QuillEventsTableProps): JSX.Element {
    const dataKey = `DataNode.${uniqueKey}`
    const insightProps: InsightLogicProps<DataTableNode> = context.insightProps || {
        dashboardItemId: `new-AdHoc.${dataKey}`,
        dataNodeCollectionId: dataKey,
    }
    const dataNodeLogicProps: DataNodeLogicProps = {
        query: query.source,
        key: context.dataNodeLogicKey ?? insightVizDataNodeKey(insightProps),
        retainResponseOnUnmount: insightProps.retainResponseOnUnmount,
        dataNodeCollectionId: context.insightProps?.dataNodeCollectionId || dataKey,
        refresh: context.refresh,
        maxPaginationLimit: context.dataTableMaxPaginationLimit,
        maxPaginationRows: context.dataTableMaxPaginationRows,
        limitContext: context.limitContext,
        captureQueryTelemetry: context.dataTableCaptureQueryTelemetry,
    }
    const dataTableLogicProps: DataTableLogicProps = {
        query,
        vizKey: uniqueKey,
        dataKey,
        dataNodeLogicKey: dataNodeLogicProps.key,
        context,
    }
    const {
        response,
        responseLoading,
        responseError,
        responseErrorObject,
        queryId,
        queryCancelled,
        nextDataLoading,
        newDataLoading,
    } = useValues(dataNodeLogic(dataNodeLogicProps))
    const { loadData } = useActions(dataNodeLogic(dataNodeLogicProps))
    const { dataTableRows, columnsInResponse, columnsInQuery, queryWithDefaults, sourceFeatures } = useValues(
        dataTableLogic(dataTableLogicProps)
    )
    useAttachedLogic(dataNodeLogic(dataNodeLogicProps), attachTo)
    useAttachedLogic(dataTableLogic(dataTableLogicProps), attachTo)

    const rows = dataTableRows ?? NO_ROWS
    const allColumns = columnsInResponse ?? columnsInQuery
    const eventIndex = columnsInResponse?.indexOf('*') ?? -1
    const showRowActions =
        rows.length > 0 &&
        queryWithDefaults.showActions &&
        sourceFeatures.has(QueryFeature.eventActionsColumn) &&
        eventIndex >= 0
    const loading = responseLoading && !nextDataLoading && !newDataLoading

    const columns = useMemo((): ColumnDef<DataTableRow>[] => {
        const visibleColumns = allColumns
            .map((key, index) => ({ key, index }))
            .filter(({ key }) => key !== '*' && !query.hiddenColumns?.includes(key))
        const dataColumns = visibleColumns.map(
            ({ key, index }, position): ColumnDef<DataTableRow> => ({
                id: key,
                header: () => renderColumnMeta(key, query, context).title,
                enableSorting: false,
                cell: ({ row }) => {
                    const { result, label } = row.original
                    if (Array.isArray(result)) {
                        const value = result[index]
                        // A column with its own renderer keeps it, even when its value is a URL.
                        if (!key.startsWith('context.columns.') && typeof value === 'string' && isURL(value)) {
                            return <QuillEventUrlCell url={value} />
                        }
                        return renderColumn(key, value, result, row.index, rows.length, query, setQuery, context)
                    }
                    // quill has no full-width row, so a day separator row shows its date in the first column.
                    return label && position === 0 ? (
                        <Text size="xs" className="whitespace-nowrap text-muted-foreground">
                            {label}
                        </Text>
                    ) : null
                },
            })
        )
        if (!showRowActions) {
            return dataColumns
        }
        return [
            ...dataColumns,
            {
                id: 'actions',
                header: '',
                enableSorting: false,
                meta: { align: 'right', sticky: 'right' },
                cell: ({ row }) =>
                    Array.isArray(row.original.result) ? (
                        <div className="opacity-0 transition-opacity group-hover/row:opacity-100 focus-within:opacity-100 has-[[data-popup-open]]:opacity-100 motion-reduce:transition-none">
                            <QuillEventRowActions
                                event={row.original.result[eventIndex] as EventType}
                                hideRecordingButton={context.hideRecordingButton}
                            />
                        </div>
                    ) : null,
            },
        ]
    }, [allColumns, query, setQuery, context, rows.length, showRowActions, eventIndex])

    const sampleTable = useMemo(
        () =>
            context.dataTableSampleRows && rows.length === 0
                ? buildSampleTable(context.dataTableSampleRows, allColumns, query, context, dayjs())
                : undefined,
        [context, rows.length, allColumns, query]
    )

    const exceptionIndex = sourceFeatures.has(QueryFeature.highlightExceptionEventRows) ? eventIndex : -1
    const getRowClassName = useCallback((row: DataTableRow) => rowClassName(row, exceptionIndex), [exceptionIndex])

    const empty = loading ? (
        <QuillTableSkeleton label="Loading events" />
    ) : responseError ? (
        <InsightErrorState
            query={query}
            queryId={responseErrorObject?.queryId ?? queryId}
            titleStatus={responseErrorObject?.status}
            retryAfterTimestamp={responseErrorObject?.retryAfterTimestamp}
            excludeDetail={queryCancelled}
            onRetry={() => loadData('force_blocking')}
            title={
                queryCancelled
                    ? 'The query was cancelled'
                    : response && 'error' in response
                      ? (response.error as string)
                      : responseError
            }
        />
    ) : (
        <InsightEmptyState
            heading={context.emptyStateHeading}
            detail={context.emptyStateDetail}
            icon={context.emptyStateIcon}
            sampleDataVariant="table"
            sampleTable={sampleTable}
            insightProps={insightProps}
        />
    )

    return (
        <BindLogic logic={dataTableLogic} props={dataTableLogicProps}>
            <BindLogic logic={dataNodeLogic} props={dataNodeLogicProps}>
                <QuillSurfaceContext.Provider value={true}>
                    <section className="flex flex-col gap-2" aria-label="Events" data-quill>
                        <QuillEventsToolbar query={query} setQuery={setQuery} context={context} />
                        {/* The actions column is empty until a row is hovered, so its sticky divider would cut through the whole table. */}
                        <div
                            aria-busy={loading}
                            className={cn(
                                '[&_[data-sticky=right]]:border-l-0',
                                loading && rows.length > 0 && 'opacity-60'
                            )}
                        >
                            <DataTable
                                columns={columns}
                                data={rows}
                                fullWidth
                                size="sm"
                                rowClassName={getRowClassName}
                                empty={empty}
                            />
                        </div>
                        {rows.length > 0 && <QuillEventsTableFooter />}
                    </section>
                </QuillSurfaceContext.Provider>
            </BindLogic>
        </BindLogic>
    )
}

function rowClassName({ result }: DataTableRow, exceptionIndex: number): string {
    const event = Array.isArray(result) && exceptionIndex >= 0 ? result[exceptionIndex] : null
    return event?.event === '$exception'
        ? 'group/row [&>td:first-child]:border-l-2 [&>td:first-child]:border-l-destructive-foreground'
        : 'group/row'
}

function QuillEventsTableFooter(): JSX.Element {
    const { numberOfRows, canLoadNextData, nextDataLoading, hasMoreData } = useValues(dataNodeLogic)
    const { loadNextData } = useActions(dataNodeLogic)

    return (
        <div className="flex items-center justify-between gap-2 px-3">
            <Text size="xs" className="text-muted-foreground tabular-nums">
                {`${humanFriendlyNumber(numberOfRows ?? 0)} ${numberOfRows === 1 ? 'event' : 'events'}`}
            </Text>
            {canLoadNextData || nextDataLoading ? (
                <Button onClick={loadNextData} loading={nextDataLoading} data-attr="events-table-load-more">
                    Load more
                </Button>
            ) : hasMoreData ? (
                <Text size="xs" className="text-muted-foreground">
                    Reached the end of results
                </Text>
            ) : null}
        </div>
    )
}
