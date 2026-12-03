import type { ReplayScannerApi, VisionQuotaApi } from '../generated/api.schemas'
import type { RecordingsBlock } from '../logics/replayRecordingsLogic'
import { type HighlightFeedEmptyReason, resolveHighlightFeedEmptyReason } from './highlightFeedEmptyState'

const scanner = (overrides: Partial<ReplayScannerApi> = {}): ReplayScannerApi =>
    ({ id: 'scanner-1', enabled: true, limit_reached: false, ...overrides }) as unknown as ReplayScannerApi

const quota = (exhausted: boolean): VisionQuotaApi => ({ exhausted }) as unknown as VisionQuotaApi

describe('resolveHighlightFeedEmptyReason', () => {
    // The precedence between these is the behavior under test: a reader told the window was quiet while
    // every scanner is off would wait for highlights that never come.
    it.each<[string, ReplayScannerApi[], VisionQuotaApi | null, HighlightFeedEmptyReason, (RecordingsBlock | null)?]>([
        ['no scanners at all', [], quota(false), 'no-scanners'],
        ['recording turned off, even with no scanners', [], quota(false), 'replay-off', 'replay-off'],
        ['recording turned off, even with an exhausted budget', [scanner()], quota(true), 'replay-off', 'replay-off'],
        [
            'an exhausted budget, even with every scanner off',
            [scanner({ enabled: false })],
            quota(true),
            'quota-exhausted',
        ],
        [
            'every scanner off',
            [scanner({ enabled: false }), scanner({ id: 'b', enabled: false })],
            quota(false),
            'all-disabled',
        ],
        // Guards the empty-array trap: `[].every()` answers true, so the disabled check has to come first.
        ['every scanner off rather than capped', [scanner({ enabled: false })], quota(false), 'all-disabled'],
        [
            'every running scanner capped',
            [scanner({ limit_reached: true }), scanner({ id: 'b', limit_reached: true })],
            quota(false),
            'all-capped',
        ],
        ['a quiet window while the fleet is healthy', [scanner()], quota(false), 'quiet-window'],
        // A window is only called quiet when something is scanning; stopped scanners get their own reason.
        ['every scanner with a filter error', [scanner({ status: 'filter_error' })], quota(false), 'filter-error'],
        [
            'a filter paused by its own error',
            [scanner({ status: 'paused', status_reason: 'filter_error' })],
            quota(false),
            'filter-error',
        ],
        [
            'scanners stopped for different reasons',
            [scanner({ status: 'filter_error' }), scanner({ id: 'b', status: 'no_sampling' })],
            quota(false),
            'stuck',
        ],
        [
            'experiment scanners waiting on their experiment',
            [scanner({ status: 'paused', status_reason: 'experiment_not_running' })],
            quota(false),
            'experiment-paused',
        ],
        ['a first scan with nothing else scanning', [scanner({ status: 'starting' })], quota(false), 'first-scan'],
        [
            'a quiet window when one scanner is past its first scan',
            [scanner({ status: 'starting' }), scanner({ id: 'b', status: 'running' })],
            quota(false),
            'quiet-window',
        ],
        [
            'a quiet window while one scanner finds no matches',
            [scanner({ status: 'no_matches' }), scanner({ id: 'b', status: 'running' })],
            quota(false),
            'quiet-window',
        ],
        ['a quiet window behind schedule', [scanner({ status: 'delayed' })], quota(false), 'delayed'],
        // A capped scanner the reader already turned off says nothing about the ones still running.
        [
            'a quiet window despite a disabled capped scanner',
            [scanner({ enabled: false, limit_reached: true }), scanner({ id: 'b' })],
            quota(false),
            'quiet-window',
        ],
        // Falls through rather than claiming a block it cannot see.
        ['a quiet window when the quota snapshot never answered', [scanner()], null, 'quiet-window'],
        ['no recordings before any scanner exists', [], quota(false), 'no-recordings', 'no-recordings'],
        ['no recordings over a quiet window', [scanner()], quota(false), 'no-recordings', 'no-recordings'],
        [
            'a block before missing recordings',
            [scanner({ enabled: false })],
            quota(false),
            'all-disabled',
            'no-recordings',
        ],
        ['a quiet window while the recordings probe is unanswered', [scanner()], quota(false), 'quiet-window', null],
    ])('blames %s', (_name, scanners, quotaValue, expected, recordingsBlock = null) => {
        expect(
            resolveHighlightFeedEmptyReason({
                scanners,
                quota: quotaValue,
                recordingsBlock,
            })
        ).toBe(expected)
    })
})
