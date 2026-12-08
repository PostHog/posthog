import type { ReplayScannerApi } from '../generated/api.schemas'
import { type ScannerStatus, scannerStatus } from './scannerStatus'

export const SCANNER_RAIL_LIMIT = 8

export interface ScannerRailEntry {
    scanner: ReplayScannerApi
    status: ScannerStatus
    highlightCount: number | null
}

/** Newest first, so a scanner keeps its place while its status and counts change. */
export function scannerRailEntries(
    scanners: ReplayScannerApi[],
    countsByScanner: Record<string, number> | null
): ScannerRailEntry[] {
    return scanners
        .map((scanner) => ({
            scanner,
            status: scannerStatus(scanner),
            highlightCount: countsByScanner ? (countsByScanner[scanner.id] ?? 0) : null,
        }))
        .sort((a, b) => b.scanner.created_at.localeCompare(a.scanner.created_at))
}

export const SCANNER_RAIL_SORTS = ['newest', 'oldest', 'observations', 'name'] as const
export type ScannerRailSort = (typeof SCANNER_RAIL_SORTS)[number]

// A stored sort can outlive a rename, so anything unknown falls back to the default.
export const knownRailSort = (sort: string): ScannerRailSort =>
    (SCANNER_RAIL_SORTS as readonly string[]).includes(sort) ? (sort as ScannerRailSort) : 'newest'

export const scannerName = (scanner: ReplayScannerApi): string => scanner.name || 'Untitled scanner'

export function arrangeScannerRail(
    entries: ScannerRailEntry[],
    { onlyCreatedBy, sort }: { onlyCreatedBy: string | null; sort: ScannerRailSort }
): ScannerRailEntry[] {
    const kept = onlyCreatedBy ? entries.filter((entry) => entry.scanner.created_by?.uuid === onlyCreatedBy) : entries
    switch (sort) {
        case 'oldest':
            return [...kept].reverse()
        case 'observations':
            return [...kept].sort((a, b) => b.scanner.observations_this_period - a.scanner.observations_this_period)
        case 'name':
            return [...kept].sort((a, b) =>
                scannerName(a.scanner).localeCompare(scannerName(b.scanner), undefined, { numeric: true })
            )
        default:
            return kept
    }
}

export interface ScannerRailView {
    sort: ScannerRailSort
    onlyMine: boolean
    canFilterMine: boolean
    showsFilter: boolean
    arranged: ScannerRailEntry[]
}

/** What the rail shows for this viewer, given their saved filter and sort. */
export function scannerRailView(
    entries: ScannerRailEntry[],
    viewerUuid: string | null,
    saved: { onlyMine: boolean; sort: string }
): ScannerRailView {
    const sort = knownRailSort(saved.sort)
    const mineCount = viewerUuid ? entries.filter((entry) => entry.scanner.created_by?.uuid === viewerUuid).length : 0
    // "Only mine" means something only when the viewer made some of the scanners but not all of them.
    const canFilterMine = mineCount > 0 && mineCount < entries.length
    const onlyMine = saved.onlyMine && canFilterMine
    return {
        sort,
        onlyMine,
        canFilterMine,
        showsFilter: canFilterMine || sort !== 'newest' || entries.length > SCANNER_RAIL_LIMIT,
        arranged: arrangeScannerRail(entries, { onlyCreatedBy: onlyMine ? viewerUuid : null, sort }),
    }
}
