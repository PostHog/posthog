import type { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'
import userEvent from '@testing-library/user-event'

import { App } from 'scenes/App'

import { mswDecorator } from '~/mocks/browser'

import type {
    ArtifactApi,
    QuarantineLiftEntryApi,
    QuarantinedIdentifierEntryApi,
    RepoApi,
    RunApi,
    SnapshotApi,
} from '../generated/api.schemas'

const RUN_ID = '00000000-0000-0000-0000-0000000000aa'
const REPO_ID = '00000000-0000-0000-0000-0000000000bb'

// A deterministic 1x1 PNG so the diff viewer renders without hitting the network.
const PIXEL =
    'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='

const artifact = (contentHash: string): ArtifactApi => ({
    id: `artifact-${contentHash}`,
    content_hash: contentHash,
    width: 320,
    height: 200,
    download_url: PIXEL,
})

const repo: RepoApi = {
    id: REPO_ID,
    team_id: 1,
    repo_external_id: 99999,
    repo_full_name: 'PostHog/posthog',
    baseline_file_paths: {},
    enable_pr_comments: true,
    debt_digest_enabled: false,
    auto_quarantine_mode: 'off',
    created_at: '2026-06-10T00:00:00Z',
}

const run: RunApi = {
    id: RUN_ID,
    repo_id: REPO_ID,
    status: 'completed',
    run_type: 'storybook',
    commit_sha: 'cafef00dcafef00d',
    branch: 'feature/new-button',
    pr_number: 42,
    approved: false,
    approved_at: null,
    summary: { total: 7, changed: 2, new: 1, removed: 0, unchanged: 4 },
    error_message: null,
    created_at: '2026-06-10T00:00:00Z',
    completed_at: '2026-06-10T00:01:00Z',
    purpose: 'review',
    is_stale: false,
    metadata: {},
    gate: 'ci_job',
    search_match_type: null,
    stale_approval_count: 0,
    stale_approval_identifiers: [],
    stale_approvals_block_finalize: false,
}

const snapshot = (overrides: Partial<SnapshotApi>): SnapshotApi => ({
    id: 'snapshot-default',
    run_id: RUN_ID,
    identifier: 'Components/Button--primary',
    result: 'changed',
    classification_reason: '',
    diff_percentage: 2.4,
    diff_pixel_count: 1536,
    review_state: 'pending',
    reviewed_at: null,
    approved_hash: '',
    ...overrides,
})

const snapshots = {
    count: 4,
    next: null,
    previous: null,
    quarantined_count: 0,
    results: [
        snapshot({
            id: 'snapshot-changed',
            identifier: 'Components/Button--primary',
            result: 'changed',
            baseline_artifact: artifact('base_changed'),
            current_artifact: artifact('curr_changed'),
        }),
        snapshot({
            id: 'snapshot-new',
            identifier: 'Components/Banner--info',
            result: 'new',
            diff_percentage: null,
            diff_pixel_count: null,
            current_artifact: artifact('curr_new'),
        }),
        // A panel grew by a row, so the page below it moved. Absorbed as
        // noise, and the chip is the only trace the run leaves.
        snapshot({
            id: 'snapshot-absorbed-shift',
            identifier: 'Components/Card--with-footer',
            result: 'unchanged',
            classification_reason: 'below_threshold',
            diff_percentage: 0.03,
            diff_pixel_count: 42,
            baseline_artifact: artifact('base_absorbed'),
            current_artifact: artifact('curr_absorbed'),
            row_shift: {
                inserted_rows: 1,
                deleted_rows: 0,
                residual_percentage: 0.001,
                raw_diff_percentage: 2.4,
                bands: [{ y: 60, rows: 1, kind: 'inserted' }],
            },
        }),
        // A block appeared, so the shift is past the absorb cap and stays in review.
        snapshot({
            id: 'snapshot-layout-shift',
            identifier: 'Components/Navigation--expanded',
            result: 'changed',
            change_kind: 'layout',
            diff_percentage: 1.4,
            diff_pixel_count: 896,
            baseline_artifact: artifact('base_layout'),
            current_artifact: artifact('curr_layout'),
            row_shift: {
                inserted_rows: 40,
                deleted_rows: 12,
                residual_percentage: 0.0,
                raw_diff_percentage: 31.6,
                bands: [
                    { y: 80, rows: 40, kind: 'inserted' },
                    // A deletion at the bottom edge. Its seam sits at the image
                    // height, so the viewer must clamp it back into frame.
                    { y: 200, rows: 12, kind: 'deleted' },
                ],
            },
        }),
    ],
}

// A push to the default branch — no PR, tracking-only. Nothing to approve.
const masterRun: RunApi = {
    ...run,
    branch: 'master',
    pr_number: null,
    purpose: 'observe',
}

// A merge-queue run keeps its PR number but is tracking-only, so it must not offer approval either.
const mergeQueueRun: RunApi = {
    ...run,
    branch: 'trunk-merge/pr-42',
    purpose: 'observe',
}

const emptyList = { count: 0, next: null, previous: null, results: [] }

// The scene lists the run's snapshots twice: the changes, and with `quarantined_only` the quarantined stories.
const snapshotsMock =
    (listed: typeof snapshots, quarantined: SnapshotApi[] = []) =>
    ({ request }: { request: Request }): [number, unknown] =>
        new URL(request.url).searchParams.get('quarantined_only') === 'true'
            ? [200, { ...emptyList, count: quarantined.length, results: quarantined }]
            : [200, listed]

const meta: Meta = {
    component: App,
    title: 'Scenes-App/Visual review/Run',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-06-10',
        pageUrl: `/visual-review/repos/PostHog/posthog/runs/${RUN_ID}`,
        testOptions: { waitForSelector: '[data-attr="visual-review-add-images-to-comment"]' },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/`]: run,
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/snapshots/`]: snapshotsMock(snapshots),
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/tolerated-hashes/`]: emptyList,
                [`/api/projects/:team_id/visual_review/repos/${REPO_ID}/`]: repo,
                [`/api/projects/:team_id/visual_review/repos/${REPO_ID}/quarantine/`]: emptyList,
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/quarantine_lifts/`]: [],
                '/api/projects/:team_id/visual_review/repos/': { ...emptyList, count: 1, results: [repo] },
            },
        }),
    ],
}
export default meta

// The finalize action carries an opt-in "Also comment on the PR" checkbox beside it.
export const ReadyToFinalize: StoryObj = {}

// A default-branch run is reporting-only: no finalize action, no per-snapshot accept/reject/tolerate —
// just an informational banner. Snapshots still have changes, but there's nothing to approve.
export const TrackingOnlyMasterRun: StoryObj = {
    parameters: {
        testOptions: { waitForSelector: '[data-attr="visual-review-snapshot-thumbnail"]' },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/`]: masterRun,
            },
        }),
    ],
}

export const TrackingOnlyMergeQueueRun: StoryObj = {
    parameters: {
        testOptions: { waitForSelector: '[data-attr="visual-review-snapshot-thumbnail"]' },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/`]: mergeQueueRun,
            },
        }),
    ],
}

// A removed snapshot has no current image, so "Accept change" is disabled and finalize prunes it.
export const RemovedSnapshot: StoryObj = {
    parameters: {
        testOptions: { waitForSelector: '[data-attr="visual-review-snapshot-accept"]' },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/`]: {
                    ...run,
                    summary: { total: 1, changed: 0, new: 0, removed: 1, unchanged: 0 },
                },
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/snapshots/`]: snapshotsMock({
                    count: 1,
                    next: null,
                    previous: null,
                    quarantined_count: 0,
                    results: [
                        snapshot({
                            id: 'snapshot-removed',
                            identifier: 'Components/Legacy--card',
                            result: 'removed',
                            diff_percentage: null,
                            diff_pixel_count: null,
                            baseline_artifact: artifact('base_removed'),
                        }),
                    ],
                }),
            },
        }),
    ],
}

const HEAD_RUN_ID = '00000000-0000-0000-0000-0000000000cc'

const bob = { id: 501, first_name: 'Bob', email: 'bob@example.com' }
const alice = { id: 502, first_name: 'Alice', email: 'alice@example.com' }

// A ledger-mode run gates with a commit status, and decisions count across the runs of its pull request.
const ledgerRun: RunApi = {
    ...run,
    gate: 'commit_status',
    summary: { total: 6, changed: 2, new: 1, removed: 1, unchanged: 2 },
    head_run: { id: RUN_ID, commit_sha: run.commit_sha, status: 'completed', approved: false },
    progress: {
        total: 4,
        approved: 2,
        approved_on_earlier_commits: 2,
        approved_via_mcp: 0,
        rejected: 1,
        needs_review: 1,
        tolerated: 0,
    },
    can_finalize: false,
}

const earlierDecision = {
    via: 'web' as const,
    at: '2026-06-09T14:00:00Z',
    reason: '',
    run_id: '00000000-0000-0000-0000-0000000000dd',
    commit_sha: '5e6f7a8b9c0d1e2f',
    from_earlier_commit: true,
}

const ledgerSnapshots = {
    ...snapshots,
    count: 5,
    results: [
        snapshot({
            ...snapshots.results[0],
            review_state: 'rejected',
            decision: {
                ...earlierDecision,
                state: 'rejected',
                by: bob,
                reason: 'The hover color is too light to read on the dark theme',
                seq: 3,
            },
        }),
        snapshot({
            ...snapshots.results[1],
            review_state: 'approved',
            decision: { ...earlierDecision, state: 'approved', by: alice, seq: 1 },
        }),
        snapshots.results[2],
        snapshot({
            ...snapshots.results[3],
            review_state: 'approved',
            decision: { ...earlierDecision, state: 'approved', by: alice, seq: 2 },
        }),
        snapshot({
            id: 'snapshot-removed',
            identifier: 'Components/Legacy--card',
            result: 'removed',
            diff_percentage: null,
            diff_pixel_count: null,
            baseline_artifact: artifact('base_removed'),
        }),
    ],
}

// The newest run of a pull request carries accepts and a rejection from an earlier commit. The rejection
// blocks finalize, and someone other than the rejecter can undo it or accept anyway.
export const LedgerHeadRunWithDecisions: StoryObj = {
    parameters: {
        pageUrl: `/visual-review/repos/PostHog/posthog/runs/${RUN_ID}#snapshot=snapshot-changed`,
        testOptions: { waitForSelector: '[data-attr="visual-review-decision-line"]', snapshotBrowsers: [] },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/`]: ledgerRun,
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/snapshots/`]: snapshotsMock(ledgerSnapshots),
            },
        }),
    ],
}

// Another merge changed the baseline of two accepted snapshots. The banner names them and finalize waits for a new run.
export const LedgerHeadRunWithStaleApprovals: StoryObj = {
    parameters: {
        pageUrl: `/visual-review/repos/PostHog/posthog/runs/${RUN_ID}#snapshot=snapshot-new`,
        testOptions: {
            waitForSelector: [
                '[data-attr="visual-review-stale-approvals"]',
                '[data-attr="visual-review-decision-line"]',
            ],
        },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/`]: {
                    ...ledgerRun,
                    progress: {
                        total: 4,
                        approved: 4,
                        approved_on_earlier_commits: 4,
                        approved_via_mcp: 0,
                        rejected: 0,
                        needs_review: 0,
                        tolerated: 0,
                    },
                    stale_approval_count: 2,
                    stale_approvals_block_finalize: true,
                    stale_approval_identifiers: [
                        'Components/Search--searching--dark',
                        'Components/Search--searching--light',
                    ],
                },
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/snapshots/`]: snapshotsMock({
                    ...ledgerSnapshots,
                    results: ledgerSnapshots.results.map((s) =>
                        s.review_state === 'rejected'
                            ? {
                                  ...s,
                                  review_state: 'approved',
                                  decision: { ...earlierDecision, state: 'approved', by: alice, seq: 4 },
                              }
                            : s
                    ),
                }),
            },
        }),
    ],
}

// An older run of the pull request says where a decision made on it counts.
export const LedgerOlderRun: StoryObj = {
    parameters: {
        pageUrl: `/visual-review/repos/PostHog/posthog/runs/${RUN_ID}#snapshot=snapshot-layout-shift`,
        testOptions: { waitForSelector: '[data-attr="visual-review-decision-line"]', snapshotBrowsers: [] },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/`]: {
                    ...ledgerRun,
                    is_stale: true,
                    superseded_by_id: HEAD_RUN_ID,
                    head_run: { id: HEAD_RUN_ID, commit_sha: 'def5678a9b0c1d2e', status: 'completed', approved: false },
                },
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/snapshots/`]: snapshotsMock(ledgerSnapshots),
                [`/api/projects/:team_id/visual_review/runs/${HEAD_RUN_ID}/snapshots/`]: snapshotsMock(ledgerSnapshots),
            },
        }),
    ],
}

const repeatedTolerations = {
    count: 3,
    next: null,
    previous: null,
    results: ['2026-06-02', '2026-06-05', '2026-06-08'].map((day, index) => ({
        id: `tolerated-${index}`,
        alternate_hash: `alt_${index}`,
        baseline_hash: 'base_changed',
        reason: 'human',
        diff_percentage: 2.6,
        created_at: `${day}T10:00:00Z`,
        source_run_id: null,
    })),
}

const buttonQuarantine: QuarantinedIdentifierEntryApi = {
    id: 'quarantine-button',
    identifier: 'Components/Button--primary',
    run_type: 'storybook',
    reason: 'Hover state renders a frame late',
    source: 'human',
    expires_at: '2026-07-01T00:00:00Z',
    created_at: '2026-06-01T00:00:00Z',
    updated_at: '2026-06-01T00:00:00Z',
    lift_reason: '',
}

const pendingLift: QuarantineLiftEntryApi = {
    id: 'lift-button',
    quarantine_id: buttonQuarantine.id,
    identifier: buttonQuarantine.identifier,
    run_type: 'storybook',
    pr_number: 42,
    expected_hash: 'curr_changed',
    state: 'pending',
    detail: 'Waiting for the pull request to merge',
    source: 'human',
    created_at: '2026-06-10T00:02:00Z',
    updated_at: '2026-06-10T00:02:00Z',
}

const tooltipQuarantine: QuarantinedIdentifierEntryApi = {
    ...buttonQuarantine,
    id: 'quarantine-tooltip',
    identifier: 'Components/Tooltip--hover',
    reason: 'Tooltip fades in at a random frame',
}

const quarantinedButton = {
    ...snapshots.results[0],
    review_state: 'approved',
    approved_hash: 'curr_changed',
    is_quarantined: true,
}

// The fix for the tooltip flake renders the story as its baseline, so only the clean list reaches it.
const cleanQuarantinedTooltip = snapshot({
    id: 'snapshot-tooltip',
    identifier: tooltipQuarantine.identifier,
    result: 'unchanged',
    diff_percentage: null,
    diff_pixel_count: null,
    review_state: '',
    is_quarantined: true,
    baseline_artifact: artifact('base_tooltip'),
    current_artifact: artifact('base_tooltip'),
})

// A pull request that fixes a quarantined story asks for the quarantine to lift once it merges.
export const QuarantinedSnapshotLiftsOnMerge: StoryObj = {
    parameters: {
        pageUrl: `/visual-review/repos/PostHog/posthog/runs/${RUN_ID}#snapshot=snapshot-changed`,
        testOptions: { waitForSelector: '[data-attr="visual-review-lift-on-merge-pending"]' },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/snapshots/`]: snapshotsMock(
                    {
                        ...snapshots,
                        results: snapshots.results.map((s) => (s.id === quarantinedButton.id ? quarantinedButton : s)),
                    },
                    [quarantinedButton, cleanQuarantinedTooltip]
                ),
                [`/api/projects/:team_id/visual_review/repos/${REPO_ID}/quarantine/`]: {
                    ...emptyList,
                    count: 2,
                    results: [buttonQuarantine, tooltipQuarantine],
                },
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/quarantine_lifts/`]: [pendingLift],
            },
        }),
    ],
}

const cleanQuarantinedCard = snapshot({
    ...cleanQuarantinedTooltip,
    id: 'snapshot-card',
    identifier: 'Components/Card--hover',
    baseline_artifact: artifact('base_card'),
    current_artifact: artifact('base_card'),
})

const cleanQuarantinedMenu = snapshot({
    ...cleanQuarantinedTooltip,
    id: 'snapshot-menu',
    identifier: 'Components/Menu--open',
    baseline_artifact: artifact('base_menu'),
    current_artifact: artifact('base_menu'),
})

const cardQuarantine: QuarantinedIdentifierEntryApi = {
    ...tooltipQuarantine,
    id: 'quarantine-card',
    identifier: cleanQuarantinedCard.identifier,
    reason: 'Shadow renders a frame late',
}

const menuQuarantine: QuarantinedIdentifierEntryApi = {
    ...tooltipQuarantine,
    id: 'quarantine-menu',
    identifier: cleanQuarantinedMenu.identifier,
    reason: 'Opens at a random scroll position',
}

// The card request came from an earlier run that rendered another picture, so it would fail after the merge.
const staleCardLift: QuarantineLiftEntryApi = {
    ...pendingLift,
    id: 'lift-card',
    quarantine_id: cardQuarantine.id,
    identifier: cardQuarantine.identifier,
    expected_hash: 'older_card',
}

const tooltipLift: QuarantineLiftEntryApi = {
    ...pendingLift,
    id: 'lift-tooltip',
    quarantine_id: tooltipQuarantine.id,
    identifier: tooltipQuarantine.identifier,
    expected_hash: 'base_tooltip',
}

// The footer link opens the quarantined stories that rendered clean, grouped by their lift requests.
export const CleanQuarantinedStories: StoryObj = {
    parameters: {
        testOptions: { waitForSelector: '[data-attr="visual-review-clean-quarantined-select"]' },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/snapshots/`]: snapshotsMock(snapshots, [
                    cleanQuarantinedTooltip,
                    cleanQuarantinedCard,
                    cleanQuarantinedMenu,
                ]),
                [`/api/projects/:team_id/visual_review/repos/${REPO_ID}/quarantine/`]: {
                    ...emptyList,
                    count: 3,
                    results: [tooltipQuarantine, cardQuarantine, menuQuarantine],
                },
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/quarantine_lifts/`]: [tooltipLift, staleCardLift],
            },
        }),
    ],
    play: async () => {
        const toggle = await waitFor(() => {
            const element = document.querySelector<HTMLButtonElement>(
                '[data-attr="visual-review-toggle-clean-quarantined"]'
            )
            if (!element) {
                throw new Error('Clean quarantined toggle not yet rendered')
            }
            return element
        })
        await userEvent.click(toggle)
        await waitFor(() => {
            if (!document.querySelector('[data-attr="visual-review-clean-quarantined-select"]')) {
                throw new Error('Clean quarantined list not yet rendered')
            }
        })
    },
}

// A snapshot tolerated three times this month keeps changing. Clicking Tolerate offers a quarantine first.
// Keep this story last: its dialog opens on its own React root, outlives the story, and covers the next one.
export const TolerateSuggestsQuarantine: StoryObj = {
    parameters: {
        // Not `fullscreen`: the runner rejects snapshotTargetSelector for fullscreen stories.
        layout: 'padded',
        testOptions: {
            waitForSelector: '[data-attr="visual-review-tolerate-nudge-quarantine"]',
            snapshotTargetSelector: '.LemonModal',
        },
    },
    decorators: [
        mswDecorator({
            get: {
                [`/api/projects/:team_id/visual_review/runs/${RUN_ID}/tolerated-hashes/`]: repeatedTolerations,
            },
        }),
    ],
    play: async () => {
        const tolerateButton = await waitFor(() => {
            const element = document.querySelector<HTMLButtonElement>('[data-attr="visual-review-snapshot-tolerate"]')
            // The nudge reads the tolerated hashes, so wait for the sidebar to list them.
            if (!element || !document.body.textContent?.includes('alt_0')) {
                throw new Error('Tolerate button or tolerated hashes not yet rendered')
            }
            return element
        })
        await userEvent.click(tolerateButton)
    },
}
