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
            // The list API leaves out a default sampling rate, which only feeds wording the rail never shows.
            status: scannerStatus({ ...scanner, sampling_rate: scanner.sampling_rate ?? 1 }),
            highlightCount: countsByScanner ? (countsByScanner[scanner.id] ?? 0) : null,
        }))
        .sort((a, b) => b.scanner.created_at.localeCompare(a.scanner.created_at))
}
