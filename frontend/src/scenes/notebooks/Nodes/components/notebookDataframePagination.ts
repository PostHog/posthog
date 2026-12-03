import { NotebookDataframeResult } from '../pythonExecution'

export const DATAFRAME_PAGE_SIZE_OPTIONS = [10, 20, 50, 100]

export type NotebookDataframePagination = {
    hasPrevious: boolean
    hasNext: boolean
    isInitialLoading: boolean
    rangeLabel: string
}

/** Pagination state shared by the Lemon and quill dataframe tables. `hasMore` set means the total is unknown. */
export function getNotebookDataframePagination({
    result,
    loading,
    page,
    pageSize,
    hasMore,
}: {
    result: NotebookDataframeResult | null
    loading: boolean
    page: number
    pageSize: number
    hasMore?: boolean
}): NotebookDataframePagination {
    const isUnknownTotal = hasMore !== undefined
    const rowCount = result?.rowCount ?? 0
    const rowsShown = result?.rows.length ?? 0
    const startIndex = rowsShown > 0 ? (page - 1) * pageSize + 1 : 0
    const endIndex = isUnknownTotal
        ? rowsShown > 0
            ? startIndex + rowsShown - 1
            : 0
        : rowCount > 0
          ? Math.min(page * pageSize, rowCount)
          : 0
    const rangeLabel = isUnknownTotal
        ? rowsShown === 0
            ? 'No rows'
            : `${startIndex}-${endIndex}`
        : rowCount === 0
          ? 'No rows'
          : `${startIndex}-${endIndex} of ${rowCount}`
    return {
        hasPrevious: page > 1,
        hasNext: isUnknownTotal ? !!hasMore : endIndex < rowCount,
        isInitialLoading: loading && rowCount === 0,
        rangeLabel,
    }
}

export const formatDataframeCellValue = (value: unknown): string => {
    if (value === null || value === undefined) {
        return ''
    }
    if (typeof value === 'string') {
        return value
    }
    if (typeof value === 'number' || typeof value === 'boolean') {
        return String(value)
    }
    try {
        return JSON.stringify(value)
    } catch {
        return String(value)
    }
}

export const withRowIds = (
    rows: Record<string, any>[] | undefined,
    page: number,
    pageSize: number
): Record<string, any>[] => {
    const baseIndex = (page - 1) * pageSize
    return rows?.map((row, index) => ({ ...row, __rowId: baseIndex + index })) ?? []
}
