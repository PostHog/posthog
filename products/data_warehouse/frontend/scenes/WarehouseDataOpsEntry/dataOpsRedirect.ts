import { urls } from 'scenes/urls'

import type { DataOpsVariant } from '../DataOpsScene/dataOpsVariant'

/** Where `/data-ops` sends this person, or null when Data ops is the page to show. */
export function dataOpsRedirectTarget(
    consoleOn: boolean,
    variant: DataOpsVariant | null,
    searchParams: Record<string, unknown>
): string | null {
    // Without either scene flag there is no Data ops page, but older pins still link here.
    // Send them where `/data-warehouse` goes rather than to a 404.
    if (!variant) {
        return urls.sources()
    }
    // The console works through Trino, so only the Trino variant leaves Data ops. The DuckDB variant has no console page.
    if (!consoleOn || variant !== 'trino') {
        return null
    }
    // Each Data ops tab has a new home in the console.
    switch (searchParams.tab) {
        case 'monitoring':
            return `${urls.warehouseQueries()}?tab=performance`
        case 'settings':
            return urls.warehouseSettings()
        default:
            return urls.warehousePostHogData()
    }
}
