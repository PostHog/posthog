import type { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import {
    type PaginatedSignalReportListListApi,
    type PaginatedSpaceListApi,
    type PaginatedSpaceMemoryEntryListApi,
    type PaginatedSpaceSpecListApi,
    type SignalReportListApi,
    SignalReportStatusEnumApi,
    SignalReportWorkStateEnumApi,
    type SignalScoutConfigApi,
    type SignalScoutRunSummaryApi,
    SignalSpaceSpecStateEnumApi,
    type SpaceApi,
    type SpaceContextApi,
    SpaceMemoryKindEnumApi,
    SpaceSetupStatusEnumApi,
    type SpaceSpecApi,
    type SpaceSpecDetailApi,
    SpaceSpecProposerKindEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { userEvent } from 'storybook/test'

import { mockScoutConfigs } from '../inbox/__mocks__/scoutConfigs'
import { SpacePage } from './SpacePage'
import { inboxSpaceUrl } from './spaceUrls'

const SPACE_ID = '11111111-1111-4111-8111-111111111111'
const SPEC_PROPOSED_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
const SPEC_DRAFT_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'

const MOCK_SPACE: SpaceApi = {
    id: SPACE_ID,
    name: 'Checkout',
    description: 'Cart, payment form, and receipt emails. Watch checkout drop-offs and payment retries.',
    collection_id: '22222222-2222-4222-8222-222222222222',
    collection_path: 'Checkout',
    context_notebook_short_id: 'nb-checkout',
    goals: [
        {
            id: 'goal-1',
            text: 'Keep checkout completion above 65% on web and mobile.',
            position: 0,
            insight: null,
        },
    ],
    counts: { open_reports: 4, scouts: 2, open_specs: 2 },
    created_by: null,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-04T15:00:00Z',
}

const MOCK_SPACES_LIST: PaginatedSpaceListApi = {
    count: 1,
    next: null,
    previous: null,
    results: [MOCK_SPACE],
}

function makeReport(overrides: Partial<SignalReportListApi> & { id: string; title: string }): SignalReportListApi {
    return {
        summary: 'Checkout investigation summary.',
        summary_lead: 'Checkout investigation summary.',
        reviewer_assignment: null,
        status: SignalReportStatusEnumApi.Ready,
        total_weight: 8,
        signal_count: 3,
        signals_at_run: 3,
        collapsed_note_count: 0,
        startup_failure: null,
        created_at: '2026-12-04T15:00:00Z',
        updated_at: '2026-12-05T09:00:00Z',
        artefact_count: 2,
        charts: [],
        metrics: [],
        suggested_prompts: [],
        tags: ['checkout'],
        source_suggestion: null,
        priority: 'P1',
        actionability: 'immediately_actionable',
        already_addressed: false,
        decisions: null,
        dismissal_reason: null,
        dismissal_note: null,
        suppression_source: null,
        suppression_explanation: null,
        repo_slug: 'example/shop',
        is_self_improvement_report: false,
        research_context: null,
        is_suggested_reviewer: false,
        source_products: [],
        scout_name: null,
        implementation_pr_url: null,
        pull_requests: [],
        implementation_pr_state: null,
        implementation_pr_merged: false,
        tracker_issue_url: null,
        tracker_issue_reference: null,
        tracker_issue_error: null,
        source_issues: [],
        work_state: SignalReportWorkStateEnumApi.Unclaimed,
        assignee: null,
        implementation_in_flight: false,
        refund: null,
        refund_ineligibility_reason: null,
        billing_exempt_reason: null,
        channel_id: null,
        space_ids: [SPACE_ID],
        ranking: { status: 'unscored' } as SignalReportListApi['ranking'],
        plan: null,
        inbox_merge_key: null,
        personal_tier: null,
        personal_reason: null,
        suggested_reviewer_count: 0,
        monitoring_summary: null,
        monitoring_outcome: null,
        link_summary: null,
        ...overrides,
    }
}

const MOCK_NEEDS_YOU_REPORTS: PaginatedSignalReportListListApi = {
    count: 1,
    next: null,
    previous: null,
    results: [
        makeReport({
            id: '55555555-5555-4555-8555-555555555551',
            title: 'Card retry button stalls after 3DS challenge on iOS Safari',
            status: SignalReportStatusEnumApi.PendingInput,
            priority: 'P0',
            is_suggested_reviewer: true,
            updated_at: '2026-12-05T11:10:00Z',
        }),
    ],
}

const MOCK_RECENT_REPORTS: PaginatedSignalReportListListApi = {
    count: 2,
    next: null,
    previous: null,
    results: [
        ...MOCK_NEEDS_YOU_REPORTS.results,
        makeReport({
            id: '55555555-5555-4555-8555-555555555552',
            title: 'Tax calculation rounds differently between cart summary and receipt',
            status: SignalReportStatusEnumApi.Ready,
            priority: 'P1',
            created_at: '2026-12-05T09:30:00Z',
        }),
    ],
}

const MOCK_SPEC_DETAILS: Record<string, SpaceSpecDetailApi> = {
    [SPEC_PROPOSED_ID]: {
        id: SPEC_PROPOSED_ID,
        title: 'Retry transient 3DS timeouts before showing a card decline error',
        state: SignalSpaceSpecStateEnumApi.Proposed,
        owner: null,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Scout, name: 'signals-scout-checkout-errors' },
        evidence: [
            {
                report_id: '55555555-5555-4555-8555-555555555551',
                title: 'Card retry button stalls after 3DS challenge on iOS Safari',
                status: SignalReportStatusEnumApi.PendingInput,
            },
        ],
        evidence_count: 1,
        notebook_short_id: 'nb-spec-3ds',
        body_version: 1,
        created_at: '2026-12-05T09:30:00Z',
        updated_at: '2026-12-05T10:15:00Z',
        body_markdown: '## Problem\n\n3DS timeouts on mobile Safari show a generic decline message too early.',
    },
    [SPEC_DRAFT_ID]: {
        id: SPEC_DRAFT_ID,
        title: 'Preserve promo code across currency switches',
        state: SignalSpaceSpecStateEnumApi.Draft,
        owner: null,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Person, name: 'Alex Rivera' },
        evidence: [],
        evidence_count: 0,
        notebook_short_id: 'nb-spec-promo',
        body_version: 2,
        created_at: '2026-12-04T14:00:00Z',
        updated_at: '2026-12-04T18:00:00Z',
        body_markdown: '## Summary\n\nKeep valid promo codes applied when the buyer switches billing currency.',
    },
}

const MOCK_SPECS: SpaceSpecApi[] = Object.values(MOCK_SPEC_DETAILS).map(
    ({ body_markdown: _body, ...summary }) => summary
)

const MOCK_SCOUTS: SignalScoutConfigApi[] = [
    {
        ...mockScoutConfigs[0],
        id: 'scout-checkout-errors',
        skill_name: 'signals-scout-checkout-errors',
        display_name: 'Checkout Error Tracking',
        run_interval_minutes: 60,
        last_run_at: '2026-12-05T11:15:00Z',
        space_id: SPACE_ID,
    },
    {
        ...mockScoutConfigs[1],
        id: 'scout-payment-funnel',
        skill_name: 'signals-scout-payment-funnel',
        display_name: 'Payment Funnel Watcher',
        run_cron_schedule: '0 9 * * 1-5',
        last_run_at: '2026-12-05T09:00:00Z',
        space_id: SPACE_ID,
    },
]

const MOCK_LATEST_RUNS: SignalScoutRunSummaryApi[] = [
    {
        run_id: 'run-1',
        task_id: 'task-1',
        skill_name: 'signals-scout-checkout-errors',
        skill_version: 1,
        total_spend: null,
        status: 'completed',
        created_at: '2026-12-05T11:15:00Z',
        started_at: '2026-12-05T11:15:00Z',
        completed_at: '2026-12-05T11:18:00Z',
        emitted_count: 1,
        emitted_finding_ids: ['finding-1'],
        emitted_report_ids: [],
        edited_report_ids: [],
        sent_message_count: 0,
        summary: 'Found a 3DS timeout spike on iOS Safari.',
        summary_lead: 'Found a 3DS timeout spike on iOS Safari.',
        error: null,
        failure_reason: null,
        metadata: {},
    },
]

const MOCK_CONTEXT: SpaceContextApi = {
    notebook_short_id: 'nb-checkout',
    markdown: '## What this space is for\nCart, payment form, and receipt emails for the self-serve web checkout.',
    version: 3,
    updated_at: '2026-12-05T09:30:00Z',
    updated_by: null,
}

const MOCK_MEMORY: PaginatedSpaceMemoryEntryListApi = {
    count: 1,
    next: null,
    previous: null,
    results: [
        {
            key: 'learned:apple-pay-safari-private-mode',
            content: 'Apple Pay does not initialize in Safari private windows on iOS 18.',
            kind: SpaceMemoryKindEnumApi.Learned,
            scout_name: 'signals-scout-payment-funnel',
            updated_at: '2026-12-05T08:45:00Z',
        },
    ],
}

const meta: Meta<typeof SpacePage> = {
    title: 'Scenes-App/Signals/Spaces/Space page',
    component: SpacePage,
    args: {
        spaceId: SPACE_ID,
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [200, MOCK_SPACES_LIST],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
                '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    if (search.get('needs_you') === 'true') {
                        return [200, MOCK_NEEDS_YOU_REPORTS]
                    }
                    return [200, MOCK_RECENT_REPORTS]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': ({ request }) => {
                    const state = new URL(request.url).searchParams.get('state')
                    const results = state ? MOCK_SPECS.filter((spec) => spec.state === state) : MOCK_SPECS
                    const response: PaginatedSpaceSpecListApi = {
                        count: results.length,
                        next: null,
                        previous: null,
                        results,
                    }
                    return [200, response]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': ({ params }) => {
                    const detail = MOCK_SPEC_DETAILS[String(params.spec_id).toLowerCase()]
                    return detail ? [200, detail] : [404, { detail: 'Spec not found.' }]
                },
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [200, MOCK_CONTEXT],
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => [200, MOCK_MEMORY],
                '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    const matching = spaceId ? MOCK_SCOUTS.filter((scout) => scout.space_id === spaceId) : MOCK_SCOUTS
                    return [200, matching]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, MOCK_LATEST_RUNS],
                '/api/projects/:team_id/insights/': () => [200, { count: 0, next: null, previous: null, results: [] }],
                '/api/environments/:team_id/insights/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
            },
        }),
    ],
    parameters: {
        layout: 'padded',
        mockDate: '2026-12-05 12:00:00',
        pageUrl: inboxSpaceUrl(SPACE_ID),
        featureFlags: {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
            [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
        },
        testOptions: {
            snapshotBrowsers: [],
            waitForSelector: '[data-attr="inbox-space-recent-reports-list"]',
        },
    },
}
export default meta

type Story = StoryObj<typeof SpacePage>

export const Overview: Story = {}

export const SpecsTabFromUrl: Story = {
    parameters: {
        pageUrl: inboxSpaceUrl(SPACE_ID, 'specs'),
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-specs-group-proposed"]',
        },
    },
}

export const PhoneWidth: Story = {
    render: (args) => (
        <div className="w-full max-w-[390px] border border-border bg-background">
            <SpacePage {...args} />
        </div>
    ),
}

export const PhoneWidthRenaming: Story = {
    render: (args) => (
        <div className="w-full max-w-[360px] border border-border bg-background">
            <SpacePage {...args} />
        </div>
    ),
    play: async ({ canvasElement }) => {
        const renameButton = await waitFor(() => {
            const button = canvasElement.querySelector<HTMLButtonElement>('[data-attr="inbox-space-rename-start"]')
            if (!button) {
                throw new Error('Rename button not rendered yet')
            }
            return button
        })
        await userEvent.click(renameButton)
        await waitFor(() => {
            if (!canvasElement.querySelector('[data-attr="inbox-space-rename-input"]')) {
                throw new Error('Rename input not rendered yet')
            }
        })
    },
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-rename-input"]',
        },
    },
}
