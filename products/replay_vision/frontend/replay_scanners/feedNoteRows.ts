import { urls } from 'scenes/urls'

import type { ReplayScannerApi } from '../generated/api.schemas'
import { formatCreditCount } from '../utils/credits'
import { type StatusTone, statusLabel } from './components/ScannerStatusLabel'
import type { HighlightFeedEmptyReason } from './highlightFeedEmptyState'
import { stuckKind } from './highlightFeedEmptyState'
import { type ScannerStatus, scannerStatus } from './scannerStatus'

/** What a scanner row in an empty note offers: a save that turns it on, or a page that holds the fix. */
export type FeedNoteRowAction = { label: string; kind: 'turn-on' } | { label: string; kind: 'link'; to: string }

export interface FeedNoteRow {
    scanner: ReplayScannerApi
    tone: StatusTone
    meta: string
    action: FeedNoteRowAction | null
}

// More rows than this push the note's own buttons off screen, so the rest are counted instead.
export const FEED_NOTE_MAX_ROWS = 5

function meta(scanner: ReplayScannerApi, status: ScannerStatus): string {
    switch (status.kind) {
        case 'off':
            return status.reason && status.reason !== 'manual' ? statusLabel(status).label : 'Off'
        case 'limit_reached':
            return scanner.credit_limit
                ? `${scanner.credits_used_against_limit.toLocaleString('en-US')} of ${formatCreditCount(scanner.credit_limit)} this month`
                : 'Hit its credit limit'
        case 'filter_error':
            return status.message || 'Its filters have an error'
        case 'no_matches':
            return status.drought.everScanned
                ? 'No matching recordings since its last edit'
                : "Hasn't matched a recording yet"
        case 'no_sampling':
            return 'Sampling is 0%'
        case 'paused':
            return status.reason === 'experiment_not_running'
                ? "Its experiment isn't running"
                : statusLabel(status).label
        case 'starting':
            return 'First scan in progress'
        default:
            return statusLabel(status).label
    }
}

function action(scanner: ReplayScannerApi, status: ScannerStatus): FeedNoteRowAction | null {
    const triggers = { label: 'Edit filters', kind: 'link', to: urls.replayVisionScannerTriggers(scanner.id) } as const
    const budget = urls.replayVisionScannerBudget(scanner.id)
    switch (status.kind) {
        case 'off':
            switch (status.reason) {
                case 'experiment_deleted':
                    return null
                case 'no_ai_consent':
                    return { label: 'Allow AI', kind: 'turn-on' }
                case 'creator_lost_access':
                    return { label: 'Take over', kind: 'turn-on' }
                default:
                    return { label: 'Turn on', kind: 'turn-on' }
            }
        case 'limit_reached':
            return { label: 'Raise limit', kind: 'link', to: budget }
        case 'filter_error':
        case 'no_matches':
            return triggers
        case 'no_sampling':
            return { label: 'Edit sampling', kind: 'link', to: budget }
        case 'paused': {
            if (status.reason === 'credit_limit') {
                return { label: 'Raise limit', kind: 'link', to: budget }
            }
            if (status.reason === 'filter_error') {
                return triggers
            }
            const experimentId = scanner.experiment_targeting?.experiment_id
            return status.reason === 'experiment_not_running' && experimentId
                ? { label: 'Open', kind: 'link', to: urls.experiment(experimentId) }
                : null
        }
        default:
            return null
    }
}

function toRow(scanner: ReplayScannerApi): FeedNoteRow {
    const status = scannerStatus(scanner)
    return { scanner, tone: statusLabel(status).tone, meta: meta(scanner, status), action: action(scanner, status) }
}

/** The scanners an empty note lists for its reason: the ones it is about, each with its own fix. */
export function feedNoteRows(reason: HighlightFeedEmptyReason, scanners: ReplayScannerApi[]): FeedNoteRow[] {
    const picked = scanners.filter((scanner) => {
        const status = scannerStatus(scanner)
        switch (reason) {
            case 'all-disabled':
                return !scanner.enabled
            case 'first-scan':
                return scanner.enabled && status.kind === 'starting'
            case 'stuck':
                return !scanner.enabled || stuckKind(status) !== null
            case 'all-capped':
            case 'filter-error':
            case 'no-matches':
            case 'no-sampling':
            case 'experiment-paused':
                return scanner.enabled && stuckKind(status) === reason
            default:
                return false
        }
    })
    return picked.map(toRow)
}
