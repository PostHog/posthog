import { urls } from 'scenes/urls'

import type { ReplayScannerApi, VisionQuotaApi } from '../generated/api.schemas'
import type { RecordingsBlock } from '../logics/replayRecordingsLogic'
import { type ScannerStatus, scannerStatus } from './scannerStatus'

/**
 * Why the highlight feed came back with nothing. Each value is a different answer for the
 * reader, so they get different copy and a different next step.
 */
export type HighlightFeedEmptyReason =
    | 'replay-off'
    | 'no-recordings'
    | 'no-scanners'
    | 'quota-exhausted'
    | 'all-disabled'
    | 'all-capped'
    | 'filter-error'
    | 'no-matches'
    | 'no-sampling'
    | 'experiment-paused'
    | 'stuck'
    | 'first-scan'
    | 'delayed'
    | 'quiet-window'

/** The reasons no new sessions can reach the feed, whether or not it still has older ones to show. */
export type HighlightFeedBlockReason = 'quota-exhausted' | 'all-disabled' | 'all-capped'

const SEE_USAGE = {
    label: 'See usage',
    url: urls.replayVisionUsage,
    // Pinned: data-attr values feed autocapture insights.
    dataAttr: 'vision-highlight-feed-see-usage',
    bannerDataAttr: 'vision-highlight-feed-banner-see-usage',
}

/** What blocks the feed, and where the reader lifts the block. Both the banner and the empty note use it. */
export const HIGHLIGHT_FEED_BLOCKS: Record<
    HighlightFeedBlockReason,
    {
        cause: string
        fix: string
        /** Null where the fix is already on screen, like the scanner rail beside the feed. */
        action: { label: string; url: () => string; dataAttr: string; bannerDataAttr: string } | null
    }
> = {
    'all-disabled': {
        cause: 'All scanners on this project are off.',
        fix: 'Turn one on to scan new recordings again.',
        action: null,
    },
    'quota-exhausted': {
        cause: 'Your Replay Vision credits are used up for this period.',
        fix: 'Raise the limit to scan new recordings again.',
        action: SEE_USAGE,
    },
    'all-capped': {
        cause: 'Every running scanner has reached its credit limit for this period.',
        fix: "Raise a scanner's limit to scan new recordings again.",
        action: SEE_USAGE,
    },
}

export function isHighlightFeedBlock(reason: HighlightFeedEmptyReason | null): reason is HighlightFeedBlockReason {
    return reason !== null && reason in HIGHLIGHT_FEED_BLOCKS
}

export interface HighlightFeedEmptyInput {
    scanners: ReplayScannerApi[]
    /** Null when the snapshot has not answered, which reads here as "no block seen". */
    quota: VisionQuotaApi | null
    /** Null when recordings reach the scanners, or when nothing has answered yet. */
    recordingsBlock: RecordingsBlock | null
}

/**
 * Resolves the one reason to show. Project-wide blocks come first, then scanners that are on but
 * cannot scan, so a quiet window is only claimed when something is actually scanning.
 */
export function resolveHighlightFeedEmptyReason({
    scanners,
    quota,
    recordingsBlock,
}: HighlightFeedEmptyInput): HighlightFeedEmptyReason {
    if (recordingsBlock === 'replay-off') {
        return 'replay-off'
    }
    if (scanners.length === 0) {
        if (recordingsBlock === 'no-recordings') {
            return 'no-recordings'
        }
        // The scene gate answers this one first, so the feed sees it only when the setup probe
        // failed open. The tab still has to offer the way in.
        return 'no-scanners'
    }
    // An exhausted budget skips the sweeps whatever the scanners say, so it is checked before them.
    if (quota?.exhausted) {
        return 'quota-exhausted'
    }
    const enabledScanners = scanners.filter((scanner) => scanner.enabled)
    if (enabledScanners.length === 0) {
        return 'all-disabled'
    }
    if (enabledScanners.every((scanner) => scanner.limit_reached)) {
        return 'all-capped'
    }
    if (recordingsBlock === 'no-recordings') {
        return 'no-recordings'
    }
    const kinds = enabledScanners.map((scanner) => stuckKind(scannerStatus(scanner)))
    // Every scanner that is on is stopped, so the feed says what each one needs rather than calling the window quiet.
    if (kinds.every((kind) => kind !== null)) {
        return kinds.every((kind) => kind === kinds[0]) ? (kinds[0] as HighlightFeedEmptyReason) : 'stuck'
    }
    const statuses = enabledScanners.map((scanner) => scannerStatus(scanner).kind)
    if (statuses.some((kind) => kind === 'starting') && !statuses.some(isScanning)) {
        return 'first-scan'
    }
    return statuses.includes('delayed') ? 'delayed' : 'quiet-window'
}

/** The reason a scanner that is on cannot scan, or null when it can. */
export function stuckKind(status: ScannerStatus): HighlightFeedEmptyReason | null {
    switch (status.kind) {
        case 'limit_reached':
            return 'all-capped'
        case 'filter_error':
            return 'filter-error'
        case 'no_matches':
            return 'no-matches'
        case 'no_sampling':
            return 'no-sampling'
        case 'paused':
            return status.reason === 'experiment_not_running'
                ? 'experiment-paused'
                : status.reason === 'filter_error'
                  ? 'filter-error'
                  : status.reason === 'credit_limit'
                    ? 'all-capped'
                    : 'stuck'
        default:
            return null
    }
}

function isScanning(kind: ScannerStatus['kind']): boolean {
    return kind === 'running' || kind === 'delayed' || kind === 'throttled'
}
