import { useMemo } from 'react'

import { LemonButton, LemonSelect, LemonTable, Spinner } from '@posthog/lemon-ui'

import { LemonTableColumn } from 'lib/lemon-ui/LemonTable'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { NotebookDataframeResult } from '../pythonExecution'
import { NotebookDataframeCell } from './NotebookDataframeCell'
import { DATAFRAME_PAGE_SIZE_OPTIONS, getNotebookDataframePagination, withRowIds } from './notebookDataframePagination'
import { QuillNotebookDataframeTable } from './QuillNotebookDataframeTable'

export type NotebookDataframeTableProps = {
    result: NotebookDataframeResult | null
    loading: boolean
    page: number
    pageSize: number
    /** Unknown-total mode: when set, Next is driven by this flag and no total is shown
     * (push-to-CH paging can't know the full count without an extra query). */
    hasMore?: boolean
    /** Disables all pagination controls, e.g. while a page fetch is already in flight. */
    paginationDisabledReason?: string
    /** Clamp long cell values to a single line (ellipsis); hover shows the full value, double-click
     * expands it inline. Keeps a wide text column from blowing up row height. */
    truncateCells?: boolean
    onNextPage: () => void
    onPreviousPage: () => void
    onPageSizeChange: (pageSize: number) => void
}

export const NotebookDataframeTable = (props: NotebookDataframeTableProps): JSX.Element => {
    const quillSurface = useQuillSurface()
    return quillSurface ? <QuillNotebookDataframeTable {...props} /> : <LemonNotebookDataframeTable {...props} />
}

function LemonNotebookDataframeTable(props: NotebookDataframeTableProps): JSX.Element {
    const {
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
    } = props
    const columns = useMemo<LemonTableColumn<Record<string, any>, keyof Record<string, any> | undefined>[]>(() => {
        return (
            result?.columns.map((column, index) => ({
                title: column,
                key: `${column}-${index}`,
                dataIndex: column,
                render: (value) => <NotebookDataframeCell value={value} truncate={truncateCells} />,
            })) ?? []
        )
    }, [result?.columns, truncateCells])

    const rowsWithIndex = useMemo(() => withRowIds(result?.rows, page, pageSize), [page, pageSize, result?.rows])
    const { hasPrevious, hasNext, isInitialLoading, rangeLabel } = getNotebookDataframePagination({
        result,
        loading,
        page,
        pageSize,
        hasMore,
    })
    const emptyState = isInitialLoading ? (
        <div className="flex items-center justify-center gap-2 py-6 text-xs text-muted">
            <Spinner className="text-base" />
            <span>Loading rows…</span>
        </div>
    ) : (
        'No rows to display.'
    )

    return (
        <div className="flex flex-col gap-2">
            <LemonTable
                className="border-b border-primary"
                data-attr="notebook-dataframe-table"
                columns={columns}
                dataSource={rowsWithIndex}
                loading={loading}
                embedded
                size="small"
                rowKey="__rowId"
                emptyState={emptyState}
                loadingSkeletonRows={pageSize}
            />
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted">
                <div className="flex items-center gap-2 pl-3">
                    <span>Rows per page</span>
                    <LemonSelect
                        size="small"
                        value={pageSize}
                        onChange={(value) => onPageSizeChange(value ?? pageSize)}
                        disabledReason={paginationDisabledReason}
                        options={DATAFRAME_PAGE_SIZE_OPTIONS.map((option) => ({
                            label: option.toString(),
                            value: option,
                        }))}
                    />
                </div>
                <div className="flex items-center gap-2 pr-2">
                    <span>{rangeLabel}</span>
                    <LemonButton
                        size="small"
                        onClick={onPreviousPage}
                        disabledReason={paginationDisabledReason ?? (hasPrevious ? undefined : 'No previous page')}
                    >
                        Prev
                    </LemonButton>
                    <LemonButton
                        size="small"
                        onClick={onNextPage}
                        disabledReason={paginationDisabledReason ?? (hasNext ? undefined : 'No next page')}
                    >
                        Next
                    </LemonButton>
                </div>
            </div>
        </div>
    )
}
