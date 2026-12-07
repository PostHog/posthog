import { PaginationState } from './types'

export interface PaginationNavigation {
    isPreviousAvailable: boolean
    isNextAvailable: boolean
    showPagination: boolean
    goToPrevious: () => void
    goToNext: () => void
    summary: string
}

export function getPaginationNavigation<T>(
    {
        pagination,
        currentPage,
        setCurrentPage,
        pageCount,
        dataSourcePage,
        entryCount,
        entryCountIsLowerBound,
        currentStartIndex,
        currentEndIndex,
    }: PaginationState<T>,
    nouns: [string, string] = ['entry', 'entries']
): PaginationNavigation {
    const isPreviousAvailable: boolean =
        currentPage !== null ? currentPage > 1 : !!(pagination?.controlled && pagination.onBackward)
    // A capped count does not tell where the rows end, so the next handler decides whether another page exists.
    const lastPage: number = entryCountIsLowerBound ? Infinity : (pageCount as number)
    const isNextAvailable: boolean =
        currentPage !== null && pageCount !== null && !entryCountIsLowerBound
            ? currentPage < pageCount
            : !!(pagination?.controlled && pagination.onForward)
    const showPagination: boolean = isPreviousAvailable || isNextAvailable || pagination?.hideOnSinglePage === false
    const movesPage = (pagination?.controlled && currentPage) || !pagination?.controlled

    const currentPageSize = dataSourcePage.length
    const summary =
        currentPageSize === 0
            ? `No ${nouns[1]}`
            : entryCount === null
              ? `${currentPageSize} ${currentPageSize === 1 ? nouns[0] : nouns[1]} on this page`
              : currentPageSize === 1
                ? `${currentEndIndex} of ${entryCount}${entryCountIsLowerBound ? '+' : ''} ${entryCount === 1 ? nouns[0] : nouns[1]}`
                : `${currentStartIndex + 1}-${currentEndIndex} of ${entryCount}${entryCountIsLowerBound ? '+' : ''} ${nouns[1]}`

    return {
        isPreviousAvailable,
        isNextAvailable,
        showPagination,
        goToPrevious: () => {
            if (pagination?.controlled) {
                pagination.onBackward?.()
            }
            if (movesPage) {
                setCurrentPage(Math.max(1, Math.min(lastPage, currentPage as number) - 1))
            }
        },
        goToNext: () => {
            if (pagination?.controlled) {
                pagination.onForward?.()
            }
            if (movesPage) {
                setCurrentPage(Math.min(lastPage, (currentPage as number) + 1))
            }
        },
        summary,
    }
}
