import { humanFriendlyNumber } from 'lib/utils/numbers'

export interface LoadPreviewSummary {
    rowCountLabel: string
    /** The backend applied its default row limit to a query without a LIMIT clause. */
    showRowLimitHint: boolean
    lastRefreshTimeUtc: string | null
}

export function getLoadPreviewSummary(
    response: Record<string, any> | null | undefined,
    hasMoreData: boolean,
    dataLimit: number | null | undefined
): LoadPreviewSummary {
    const resultCount = response && 'results' in response ? (response.results?.length ?? 0) : 0
    const rowCountText = resultCount === 1 ? 'one row' : `${humanFriendlyNumber(resultCount)} rows`
    const showMoreAvailable = hasMoreData && resultCount > 1
    return {
        rowCountLabel: showMoreAvailable ? `${rowCountText} loaded, more available` : `Showing ${rowCountText}`,
        showRowLimitHint: showMoreAvailable && !!dataLimit,
        lastRefreshTimeUtc: (response && 'last_refresh' in response ? response['last_refresh'] : null) ?? null,
    }
}
