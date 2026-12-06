import type { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import { quota, scanners } from '../../__mocks__/replayScannersStoryFixtures'
import type { ReplayScannerApi } from '../../generated/api.schemas'
import { HighlightFeedEmptyState, type HighlightFeedNoteReason } from './HighlightFeedEmptyState'

// One story per reason: the copy and the fix are the feature here, so a screenshot is the only way to check
// that each reads as a different answer with a different next step.
const meta: Meta<typeof HighlightFeedEmptyState> = {
    title: 'Scenes-App/Replay Vision/HighlightFeedEmptyState',
    component: HighlightFeedEmptyState,
    parameters: { mockDate: '2026-05-12T12:00:00Z' },
    decorators: [
        // The width has to come from the parent, since the snapshot runner sizes the story root to hug its
        // child. This is also the width the feed renders at.
        (Story) => (
            <div className="w-200">
                <Story />
            </div>
        ),
    ],
}
export default meta

type Story = StoryObj<typeof HighlightFeedEmptyState>

const [checkout, frustration, summary] = scanners.results as ReplayScannerApi[]

function story(reason: HighlightFeedNoteReason, fleet: Partial<ReplayScannerApi>[] = [], quotaOverrides = {}): Story {
    return {
        args: { reason },
        decorators: [
            mswDecorator({
                get: {
                    '/api/projects/:team_id/vision/scanners/': {
                        count: fleet.length,
                        next: null,
                        previous: null,
                        results: fleet,
                    },
                    '/api/projects/:team_id/vision/quota/': { ...quota, ...quotaOverrides },
                    '/api/projects/:team_id/vision/scanners/highlight_feed/': {
                        results: [],
                        has_more: false,
                        highlight_count: 0,
                        highlight_counts_by_scanner: {},
                    },
                },
            }),
        ],
    }
}

const running = (scanner: ReplayScannerApi): Partial<ReplayScannerApi> => ({
    ...scanner,
    enabled: true,
    status: 'running',
    status_reason: null,
    last_swept_at: '2026-05-12T11:50:00Z',
})

export const QuietWindow = story('quiet-window', [running(checkout), running(frustration)])
export const Delayed = story('delayed', [
    { ...running(checkout), status: 'delayed', last_swept_at: '2026-05-12T09:00:00Z' },
])
export const FirstScan = story('first-scan', [
    { ...checkout, status: 'starting' },
    { ...frustration, status: 'starting' },
])
export const AllDisabled = story('all-disabled', [
    { ...checkout, enabled: false, status: 'off', status_reason: 'manual' },
    { ...frustration, enabled: false, status: 'off', status_reason: 'no_ai_consent' },
])
export const Stuck = story('stuck', [
    { ...checkout, status: 'filter_error', filter_error: 'Cohort "Paying customers" no longer exists' },
    {
        ...frustration,
        status: 'limit_reached',
        status_reason: 'credit_limit',
        credit_limit: 500,
        credits_used_against_limit: 500,
    },
    { ...summary, enabled: false, status: 'off', status_reason: 'manual' },
])
export const FilterError = story('filter-error', [
    { ...checkout, status: 'filter_error', filter_error: 'Property "plan_tier" not found' },
])
export const NoMatches = story('no-matches', [{ ...checkout, status: 'no_matches', status_reason: 'never_matched' }])
export const NoSampling = story('no-sampling', [{ ...checkout, status: 'no_sampling', sampling_rate: 0 }])
export const ExperimentPaused = story('experiment-paused', [
    {
        ...checkout,
        status: 'paused',
        status_reason: 'experiment_not_running',
        experiment_targeting: { experiment_id: 11, variant: 'test' } as ReplayScannerApi['experiment_targeting'],
    },
])
export const AllCapped = story('all-capped', [
    {
        ...checkout,
        status: 'limit_reached',
        status_reason: 'credit_limit',
        credit_limit: 1250,
        credits_used_against_limit: 1250,
    },
])
export const QuotaExhausted = story('quota-exhausted', [running(checkout)], {
    credits_used: 10000,
    remaining: 0,
    exhausted: true,
})
export const ReplayOff = story('replay-off', [running(checkout)])
export const NoRecordings = story('no-recordings', [running(checkout)])
export const FeedFailed = story('feed-failed', [running(checkout)])
export const NoScanners = story('no-scanners')
