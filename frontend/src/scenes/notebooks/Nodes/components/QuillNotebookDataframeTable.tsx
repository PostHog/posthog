import { useMemo } from 'react'

import {
    Button,
    DataTable,
    type DataTableProps,
    Empty,
    EmptyHeader,
    EmptyTitle,
    Field,
    FieldLabel,
    Select,
    SelectContent,
    SelectGroup,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Text,
} from '@posthog/quill'

import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'

import { NotebookDataframeCell } from './NotebookDataframeCell'
import { DATAFRAME_PAGE_SIZE_OPTIONS, getNotebookDataframePagination, withRowIds } from './notebookDataframePagination'
import type { NotebookDataframeTableProps } from './NotebookDataframeTable'

type Row = Record<string, any>

export function QuillNotebookDataframeTable({
    result,
    loading,
    page,
    pageSize,
    hasMore,
    paginationDisabledReason,
    truncateCells,
    onNextPage,
    onPreviousPage,
    onPageSizeChange,
}: NotebookDataframeTableProps): JSX.Element {
    const columns = useMemo<DataTableProps<Row, unknown>['columns']>(
        () =>
            result?.columns.map((column, index) => ({
                id: `${column}-${index}`,
                header: column,
                accessorFn: (row: Row) => row[column],
                cell: ({ getValue }) => <NotebookDataframeCell value={getValue()} truncate={truncateCells} />,
            })) ?? [],
        [result?.columns, truncateCells]
    )
    const rows = useMemo(() => withRowIds(result?.rows, page, pageSize), [page, pageSize, result?.rows])
    const { hasPrevious, hasNext, isInitialLoading, rangeLabel } = getNotebookDataframePagination({
        result,
        loading,
        page,
        pageSize,
        hasMore,
    })

    return (
        <div data-quill className="flex flex-col gap-2">
            {isInitialLoading ? (
                <QuillTableSkeleton label="Loading rows" />
            ) : (
                <div
                    data-attr="notebook-dataframe-table"
                    aria-busy={loading}
                    className={loading ? 'border-b border-border opacity-50' : 'border-b border-border'}
                >
                    <DataTable
                        columns={columns}
                        data={rows}
                        size="sm"
                        fullWidth
                        getRowId={(row) => String(row.__rowId)}
                        empty={
                            <Empty>
                                <EmptyHeader>
                                    <EmptyTitle>No rows to display</EmptyTitle>
                                </EmptyHeader>
                            </Empty>
                        }
                    />
                </div>
            )}
            <div className="flex flex-wrap items-center justify-between gap-2 px-3 pb-2">
                <Field orientation="horizontal" className="w-auto">
                    <FieldLabel className="font-normal text-muted-foreground">Rows per page</FieldLabel>
                    <Select
                        value={String(pageSize)}
                        onValueChange={(value) => onPageSizeChange(value ? Number(value) : pageSize)}
                    >
                        <SelectTrigger className="w-auto" disabledReason={paginationDisabledReason}>
                            <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                            <SelectGroup>
                                {DATAFRAME_PAGE_SIZE_OPTIONS.map((option) => (
                                    <SelectItem key={option} value={String(option)}>
                                        {option}
                                    </SelectItem>
                                ))}
                            </SelectGroup>
                        </SelectContent>
                    </Select>
                </Field>
                <div className="flex items-center gap-2">
                    <Text size="xs" variant="muted" render={<span />} className="tabular-nums">
                        {rangeLabel}
                    </Text>
                    <Button
                        onClick={onPreviousPage}
                        disabledReason={paginationDisabledReason ?? (hasPrevious ? undefined : 'No previous page')}
                    >
                        Prev
                    </Button>
                    <Button
                        onClick={onNextPage}
                        disabledReason={paginationDisabledReason ?? (hasNext ? undefined : 'No next page')}
                    >
                        Next
                    </Button>
                </div>
            </div>
        </div>
    )
}
