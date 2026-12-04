import type { ColumnDef } from '@tanstack/react-table'

import { Text } from '@posthog/quill'

import { isURL } from 'lib/utils/url'

import { DataTableRow } from '~/queries/nodes/DataTable/dataTableLogic'
import { QueryFeature } from '~/queries/nodes/DataTable/queryFeatures'
import { renderColumn } from '~/queries/nodes/DataTable/renderColumn'
import { renderColumnMeta } from '~/queries/nodes/DataTable/renderColumnMeta'
import { DataTableNode } from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'
import { EventType } from '~/types'

import { QuillEventRowActions } from './QuillEventRowActions'
import { QuillEventUrlCell } from './QuillEventUrlCell'

export interface EventColumnIndexes {
    /** Index of the whole event in each result row, when the row actions show; -1 otherwise. */
    actionsEventIndex: number
    /** Index of the whole event, when exception rows are marked; -1 otherwise. */
    exceptionEventIndex: number
}

export function eventColumnIndexes(
    columnsInResponse: string[] | null,
    sourceFeatures: Set<QueryFeature>,
    showActions: boolean | undefined
): EventColumnIndexes {
    const eventIndex = columnsInResponse?.indexOf('*') ?? -1
    const actionsShown = showActions && sourceFeatures.has(QueryFeature.eventActionsColumn)
    return {
        actionsEventIndex: actionsShown ? eventIndex : -1,
        exceptionEventIndex: sourceFeatures.has(QueryFeature.highlightExceptionEventRows) ? eventIndex : -1,
    }
}

export interface EventsColumnsInput {
    allColumns: string[]
    query: DataTableNode
    setQuery: (query: DataTableNode) => void
    context: QueryContext<DataTableNode>
    rowCount: number
    actionsEventIndex: number
}

export function buildEventsColumns(input: EventsColumnsInput): ColumnDef<DataTableRow>[] {
    const dataColumns = input.allColumns
        .map((key, index) => ({ key, index }))
        .filter(({ key }) => key !== '*' && !input.query.hiddenColumns?.includes(key))
        .map(({ key, index }, position) => dataColumn(input, key, index, position))
    if (input.rowCount === 0 || input.actionsEventIndex < 0) {
        return dataColumns
    }
    return [...dataColumns, actionsColumn(input.actionsEventIndex, input.context.hideRecordingButton)]
}

function dataColumn(input: EventsColumnsInput, key: string, index: number, position: number): ColumnDef<DataTableRow> {
    const { query, setQuery, context, rowCount } = input
    return {
        id: key,
        header: () => renderColumnMeta(key, query, context).title,
        enableSorting: false,
        cell: ({ row }) => {
            const { result, label } = row.original
            if (!Array.isArray(result)) {
                // quill has no full-width row, so a day separator row shows its date in the first column.
                return label && position === 0 ? (
                    <Text size="xs" className="whitespace-nowrap text-muted-foreground">
                        {label}
                    </Text>
                ) : null
            }
            const value = result[index]
            if (!key.startsWith('context.columns.') && typeof value === 'string' && isURL(value)) {
                return <QuillEventUrlCell url={value} />
            }
            return renderColumn(key, value, result, row.index, rowCount, query, setQuery, context)
        },
    }
}

function actionsColumn(eventIndex: number, hideRecordingButton: boolean | undefined): ColumnDef<DataTableRow> {
    return {
        id: 'actions',
        header: '',
        enableSorting: false,
        meta: { align: 'right', sticky: 'right' },
        cell: ({ row }) =>
            Array.isArray(row.original.result) ? (
                <div className="opacity-0 transition-opacity group-hover/row:opacity-100 focus-within:opacity-100 has-[[data-popup-open]]:opacity-100 motion-reduce:transition-none">
                    <QuillEventRowActions
                        event={row.original.result[eventIndex] as EventType}
                        hideRecordingButton={hideRecordingButton}
                    />
                </div>
            ) : null,
    }
}

export function eventsRowClassName({ result }: DataTableRow, exceptionEventIndex: number): string {
    const event = Array.isArray(result) && exceptionEventIndex >= 0 ? result[exceptionEventIndex] : null
    return event?.event === '$exception'
        ? 'group/row [&>td:first-child]:border-l-2 [&>td:first-child]:border-l-destructive-foreground'
        : 'group/row'
}
