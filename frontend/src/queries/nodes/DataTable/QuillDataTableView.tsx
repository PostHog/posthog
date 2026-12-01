import './DataTable.scss'

import { type ColumnDef, type SortingState } from '@tanstack/react-table'
import { isValidElement, useCallback, useMemo, useRef } from 'react'

import { Card, DataTable as QuillDataTable, Separator, cn } from '@posthog/quill'

import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { ExpandableConfig, LemonTableColumn, Sorting } from 'lib/lemon-ui/LemonTable'

import { DataTableColumnMenu } from '~/queries/nodes/DataTable/buildDataTableColumnMenu'
import { DataTableRow } from '~/queries/nodes/DataTable/dataTableLogic'
import { AnyDataNode } from '~/queries/schema/schema-general'

import { QuillDataTableCellActions } from './QuillDataTableCellActions'
import { QuillDataTableColumnMenu } from './QuillDataTableColumnMenu'
import { QuillDataTableToolbar } from './QuillDataTableToolbar'

export type DataTableColumn = LemonTableColumn<DataTableRow, any> & { menu?: DataTableColumnMenu }

export interface QuillDataTableViewProps {
    hogQLEditor: React.ReactNode
    compactToolbar: boolean
    toolbarClassName?: string
    firstRowLeft: React.ReactNode[]
    firstRowRight: React.ReactNode[]
    secondRowLeft: React.ReactNode[]
    secondRowRight: React.ReactNode[]
    showFirstRow: boolean
    showSecondRow: boolean
    savedFilters: React.ReactNode
    belowToolbar: React.ReactNode
    floatingEditorButton: React.ReactNode
    showResultsTable: boolean
    allowContentScroll?: boolean
    badge: React.ReactNode
    dataAttr?: string
    stickyHeader?: boolean
    embedded?: boolean
    loading: boolean
    columns: DataTableColumn[]
    rows: DataTableRow[]
    sorting: Sorting | null
    onSort: (sorting: Sorting | null) => void
    expandable?: ExpandableConfig<DataTableRow>
    rowActions?: (row: DataTableRow) => React.ReactNode
    rowClassName: (row: DataTableRow) => string
    onRow: (row: DataTableRow) => React.HTMLProps<HTMLTableRowElement>
    pinnedColumns?: string[]
    emptyState: React.ReactNode
    footer: React.ReactNode
    groupTypes: TaxonomicFilterGroupType[]
    metadataSource: AnyDataNode
}

interface CellRepresentation {
    children?: React.ReactNode
    props?: Record<string, unknown>
}

function isCellRepresentation(value: unknown): value is CellRepresentation {
    return !!value && typeof value === 'object' && !isValidElement(value) && 'props' in value
}

function renderGroupRow(row: DataTableRow): React.ReactNode {
    return row.label ?? null
}

/** The quill view of the shared query table. It renders the toolbar and rows that `DataTable` builds, with quill parts. */
export function QuillDataTableView({
    hogQLEditor,
    compactToolbar,
    toolbarClassName,
    firstRowLeft,
    firstRowRight,
    secondRowLeft,
    secondRowRight,
    showFirstRow,
    showSecondRow,
    savedFilters,
    belowToolbar,
    floatingEditorButton,
    showResultsTable,
    allowContentScroll,
    badge,
    dataAttr,
    stickyHeader,
    embedded,
    loading,
    columns,
    rows,
    sorting,
    onSort,
    expandable,
    rowActions,
    rowClassName,
    onRow,
    pinnedColumns,
    emptyState,
    footer,
    groupTypes,
    metadataSource,
}: QuillDataTableViewProps): JSX.Element {
    // TanStack mounts each cell renderer as a component, so a renderer that changes identity remounts its cells. The
    // renderers read the row count through this ref, so loading more rows keeps the cells that are already there.
    const rowCountRef = useRef(rows.length)
    rowCountRef.current = rows.length
    // Only the first pinned column freezes: quill pins one column per side, and a second would cover the first.
    const pinnedColumn = pinnedColumns?.[0]

    const quillColumns = useMemo<ColumnDef<DataTableRow>[]>(() => {
        const definitions: ColumnDef<DataTableRow>[] = columns.map((column) => {
            const key = String(column.dataIndex)
            return {
                id: key,
                header: () => column.title ?? null,
                enableSorting: !!column.sorter,
                enableResizing: false,
                cell: ({ row }) => {
                    const output = column.render?.(undefined, row.original, row.index, rowCountRef.current)
                    const content = isCellRepresentation(output) ? output.children : (output as React.ReactNode)
                    const actions = column.cellActions?.(undefined, row.original, row.index)
                    if (!actions) {
                        return content
                    }
                    return (
                        <div className="group/cell flex min-w-0 items-center gap-1">
                            <div className="min-w-0 flex-1">{content}</div>
                            <QuillDataTableCellActions>{actions}</QuillDataTableCellActions>
                        </div>
                    )
                },
                meta: {
                    align: column.align,
                    sticky: pinnedColumn !== undefined && key === pinnedColumn ? 'left' : undefined,
                    headerActions: column.menu ? (
                        <QuillDataTableColumnMenu
                            menu={column.menu}
                            groupTypes={groupTypes}
                            metadataSource={metadataSource}
                        />
                    ) : undefined,
                },
            }
        })
        if (rowActions) {
            definitions.push({
                id: '__actions',
                header: () => <span className="sr-only">Actions</span>,
                enableSorting: false,
                enableResizing: false,
                cell: ({ row }) => rowActions(row.original),
                meta: { align: 'right' },
            })
        }
        return definitions
    }, [columns, rowActions, pinnedColumn, groupTypes, metadataSource])

    const quillSorting = useMemo<SortingState>(
        () => (sorting ? [{ id: sorting.columnKey, desc: sorting.order === -1 }] : []),
        [sorting]
    )
    const onSortingChange = useCallback(
        (next: SortingState) => {
            const [first] = next
            onSort(first ? { columnKey: first.id, order: first.desc ? -1 : 1 } : null)
        },
        [onSort]
    )

    const rowIndexByRow = useMemo(() => new Map(rows.map((row, index) => [row, index] as const)), [rows])
    const rowIndexOf = useCallback((row: DataTableRow) => rowIndexByRow.get(row) ?? -1, [rowIndexByRow])
    // The quill table memoizes its body on these callbacks, so each keeps its identity until what it reads changes.
    const rowProps = useCallback((row: DataTableRow) => onRow(row) as React.ComponentProps<'tr'>, [onRow])
    const renderExpandedRow = useCallback(
        (row: DataTableRow) => expandable?.expandedRowRender?.(row, rowIndexOf(row)) ?? null,
        [expandable, rowIndexOf]
    )
    const getRowCanExpand = useCallback(
        (row: DataTableRow) => !!expandable?.rowExpandable?.(row, rowIndexOf(row)),
        [expandable, rowIndexOf]
    )
    const expanded = useMemo(() => {
        if (!expandable?.isRowExpanded) {
            return undefined
        }
        const state: Record<string, boolean> = {}
        rows.forEach((row, index) => {
            if (expandable.isRowExpanded?.(row, index)) {
                state[String(index)] = true
            }
        })
        return state
    }, [expandable, rows])
    const onExpandedChange = useCallback(
        (next: Record<string, boolean>) => {
            rows.forEach((row, index) => {
                const isOpen = !!expanded?.[String(index)]
                const shouldOpen = !!next[String(index)]
                if (shouldOpen && !isOpen) {
                    expandable?.onRowExpand?.(row, index)
                } else if (!shouldOpen && isOpen) {
                    expandable?.onRowCollapse?.(row, index)
                }
            })
        },
        [rows, expanded, expandable]
    )

    const table = (
        <QuillDataTable
            columns={quillColumns}
            data={rows}
            size="sm"
            // No column expands, so the spare width spreads across the columns, as in the Lemon table.
            fullWidth
            stickyHeader={stickyHeader}
            className={allowContentScroll ? 'h-full' : undefined}
            getRowId={(_, index) => String(index)}
            sorting={quillSorting}
            onSortingChange={onSortingChange}
            rowClassName={rowClassName}
            rowProps={rowProps}
            renderGroupRow={renderGroupRow}
            renderExpandedRow={expandable ? renderExpandedRow : undefined}
            getRowCanExpand={expandable?.rowExpandable ? getRowCanExpand : undefined}
            expanded={expanded}
            onExpandedChange={onExpandedChange}
            footer={footer}
            loading={loading && rows.length > 0}
            // The table shows this only without rows. A null keeps the memoized body from rendering rows again.
            empty={rows.length > 0 ? null : loading ? <QuillTableSkeleton label="Loading results" /> : emptyState}
        />
    )

    return (
        <div className="relative flex h-full min-h-0 w-full flex-1 flex-col gap-2">
            {hogQLEditor}
            {compactToolbar ? (
                <>
                    <QuillDataTableToolbar
                        left={[...(showFirstRow ? firstRowLeft : []), ...(showSecondRow ? secondRowLeft : [])]}
                        right={[...(showFirstRow ? firstRowRight : []), ...(showSecondRow ? secondRowRight : [])]}
                        className={toolbarClassName}
                    />
                    {savedFilters}
                </>
            ) : (
                <>
                    {showFirstRow ? <QuillDataTableToolbar left={firstRowLeft} right={firstRowRight} /> : null}
                    {savedFilters}
                    {showFirstRow && showSecondRow ? <Separator /> : null}
                    {showSecondRow && secondRowLeft.length > 0 && secondRowRight.length > 0 ? (
                        <QuillDataTableToolbar left={secondRowLeft} right={secondRowRight} />
                    ) : null}
                </>
            )}
            {belowToolbar}
            {floatingEditorButton}
            {showResultsTable ? (
                <div
                    data-attr={dataAttr}
                    className={cn(
                        'DataTable DataTable--quill relative',
                        allowContentScroll && 'min-h-0 flex-1 overflow-hidden'
                    )}
                >
                    {badge}
                    {embedded ? (
                        table
                    ) : (
                        <Card size="sm" flush className="pt-0">
                            {table}
                        </Card>
                    )}
                </div>
            ) : null}
        </div>
    )
}
