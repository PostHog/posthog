import { urls } from 'scenes/urls'

import type { DataOpsVariant } from '../DataOpsScene/dataOpsVariant'

/** The console works through Trino, so only the Trino variant leaves Data ops. The DuckDB variant has no console page. */
export function shouldRedirectDataOps(consoleOn: boolean, variant: DataOpsVariant | null): boolean {
    return consoleOn && variant === 'trino'
}

/** Where `/data-ops` goes when the console is on. Each Data ops tab has a new home. */
export function dataOpsRedirectTarget(searchParams: Record<string, unknown>): string {
    switch (searchParams.tab) {
        case 'monitoring':
            return `${urls.warehouseQueries()}?tab=performance`
        case 'settings':
            return urls.warehouseSettings()
        default:
            return urls.warehousePostHogData()
    }
}
