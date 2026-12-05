import type { Decorator, Meta, StoryObj } from '@storybook/react'
import { useRef } from 'react'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator, useStorybookMocks } from '~/mocks/browser'
import { NodeKind } from '~/queries/schema/schema-general'
import { BaseMathType, ChartDisplayType } from '~/types'

import {
    type PaginatedSignalReportListListApi,
    type PaginatedSpaceSpecListApi,
    type PatchedSpaceGoalUpdateApi,
    type SignalReportListApi,
    SignalReportStatusEnumApi,
    SignalReportWorkStateEnumApi,
    SignalSpaceSpecStateEnumApi,
    type SpaceApi,
    type SpaceGoalApi,
    type SpaceGoalCreateApi,
    type SpaceGoalInsightApi,
    type SpaceSpecApi,
    SpaceSpecProposerKindEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { inboxSpaceUrl } from '../spaceUrls'
import { MAX_GOALS_PER_SPACE } from './overviewHelpers'
import { SpaceOverviewTab } from './SpaceOverviewTab'

const SPACE_ID = '11111111-1111-4111-8111-111111111111'
const INSIGHT_SHORT_ID = 'inschk01'

const MOCK_INSIGHT_RESULT = {
    id: 42,
    short_id: INSIGHT_SHORT_ID,
    name: 'Checkout completion rate',
    derived_name: 'Checkout completion rate',
    saved: true,
    query: {
        kind: NodeKind.InsightVizNode,
        source: {
            kind: NodeKind.TrendsQuery,
            dateRange: { date_from: '2026-11-28', date_to: '2026-12-05' },
            interval: 'day',
            series: [
                {
                    kind: NodeKind.EventsNode,
                    event: 'checkout_completed',
                    name: 'checkout_completed',
                    custom_name: 'Completed checkout',
                    math: BaseMathType.UniqueUsers,
                },
            ],
            trendsFilter: {
                display: ChartDisplayType.ActionsLineGraph,
            },
        },
    },
    result: [
        {
            action: { id: 'checkout_completed', name: 'checkout_completed', order: 0 },
            label: 'Completed checkout',
            count: 742,
            data: [88, 92, 95, 91, 97, 94, 96, 89],
            days: [
                '2026-11-28',
                '2026-11-29',
                '2026-11-30',
                '2026-12-01',
                '2026-12-02',
                '2026-12-03',
                '2026-12-04',
                '2026-12-05',
            ],
            labels: ['28-Nov', '29-Nov', '30-Nov', '1-Dec', '2-Dec', '3-Dec', '4-Dec', '5-Dec'],
        },
    ],
    last_refresh: '2026-12-05T11:30:00Z',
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

const POPULATED_SPACE: SpaceApi = {
    id: SPACE_ID,
    name: 'Checkout',
    description: 'Cart, payment form, and receipt emails. Watch checkout drop-offs and payment retries.',
    collection_id: '22222222-2222-4222-8222-222222222222',
    collection_path: 'Checkout',
    context_notebook_short_id: 'nb-checkout',
    goals: [
        {
            id: '33333333-3333-4333-8333-333333333333',
            text: 'Keep checkout completion above 65% on web and mobile.',
            position: 0,
            insight: {
                short_id: INSIGHT_SHORT_ID,
                name: 'Checkout completion rate',
                url: `/insights/${INSIGHT_SHORT_ID}`,
            },
        },
        {
            id: '44444444-4444-4444-8444-444444444444',
            text: 'Keep payment retry errors under 0.5% across all card processors.',
            position: 1,
            insight: null,
        },
    ],
    counts: { open_reports: 5, scouts: 2, open_specs: 2 },
    created_by: null,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-04T15:00:00Z',
}

const EMPTY_SPACE: SpaceApi = {
    ...POPULATED_SPACE,
    goals: [],
    counts: { open_reports: 0, scouts: 1, open_specs: 0 },
}

const NEEDS_YOU_REPORTS: PaginatedSignalReportListListApi = {
    count: 2,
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
        makeReport({
            id: '55555555-5555-4555-8555-555555555552',
            title: 'Tax calculation rounds differently between cart summary and receipt',
            status: SignalReportStatusEnumApi.Ready,
            priority: 'P1',
            updated_at: '2026-12-05T09:40:00Z',
        }),
    ],
}

const PROPOSED_SPECS: PaginatedSpaceSpecListApi = {
    count: 1,
    next: null,
    previous: null,
    results: [
        {
            id: '66666666-6666-4666-8666-666666666661',
            title: 'Unify payment timeout handling across web and mobile web',
            state: SignalSpaceSpecStateEnumApi.Proposed,
            owner: null,
            proposed_by: {
                kind: SpaceSpecProposerKindEnumApi.Scout,
                name: 'checkout-reliability',
            },
            evidence: [
                {
                    report_id: '55555555-5555-4555-8555-555555555551',
                    title: 'Card retry button stalls after 3DS challenge on iOS Safari',
                    status: SignalReportStatusEnumApi.PendingInput,
                },
            ],
            evidence_count: 3,
            notebook_short_id: 'nb-spec-1',
            body_version: 1,
            created_at: '2026-12-04T18:00:00Z',
            updated_at: '2026-12-05T10:15:00Z',
        } satisfies SpaceSpecApi,
    ],
}

const RECENT_REPORTS: PaginatedSignalReportListListApi = {
    count: 5,
    next: null,
    previous: null,
    results: [
        makeReport({
            id: '55555555-5555-4555-8555-555555555551',
            title: 'Card retry button stalls after 3DS challenge on iOS Safari',
            status: SignalReportStatusEnumApi.PendingInput,
            priority: 'P0',
            created_at: '2026-12-05T11:00:00Z',
        }),
        makeReport({
            id: '55555555-5555-4555-8555-555555555552',
            title: 'Tax calculation rounds differently between cart summary and receipt',
            status: SignalReportStatusEnumApi.Ready,
            priority: 'P1',
            created_at: '2026-12-05T09:30:00Z',
        }),
        makeReport({
            id: '55555555-5555-4555-8555-555555555553',
            title: 'Promo code input clears when switching billing currency',
            status: SignalReportStatusEnumApi.Ready,
            priority: 'P2',
            created_at: '2026-12-04T19:20:00Z',
        }),
        makeReport({
            id: '55555555-5555-4555-8555-555555555554',
            title: 'Duplicate receipt email sent on slow webhook acknowledgement',
            status: SignalReportStatusEnumApi.Monitoring,
            priority: 'P2',
            created_at: '2026-12-04T14:10:00Z',
        }),
        makeReport({
            id: '55555555-5555-4555-8555-555555555555',
            title: 'Address autocomplete drops apartment number on blur',
            status: SignalReportStatusEnumApi.Resolved,
            priority: 'P3',
            created_at: '2026-12-03T16:45:00Z',
        }),
    ],
}

const EMPTY_REPORTS: PaginatedSignalReportListListApi = {
    count: 0,
    next: null,
    previous: null,
    results: [],
}

const EMPTY_SPECS: PaginatedSpaceSpecListApi = {
    count: 0,
    next: null,
    previous: null,
    results: [],
}

function buildMockGoalInsight(shortId: string | null | undefined): SpaceGoalInsightApi | null {
    if (!shortId) {
        return null
    }
    if (shortId === INSIGHT_SHORT_ID) {
        return {
            short_id: INSIGHT_SHORT_ID,
            name: MOCK_INSIGHT_RESULT.name,
            url: `/insights/${INSIGHT_SHORT_ID}`,
        }
    }
    return {
        short_id: shortId,
        name: `Insight ${shortId}`,
        url: `/insights/${shortId}`,
    }
}

function withStatefulSpaceGoals(initialSpace: SpaceApi): Decorator {
    return function SpaceGoalsMock(Story): JSX.Element {
        const stateRef = useRef<{ goals: SpaceGoalApi[]; nextId: number } | null>(null)
        if (stateRef.current === null) {
            stateRef.current = {
                goals: initialSpace.goals.map((goal) => ({
                    ...goal,
                    insight: goal.insight ? { ...goal.insight } : null,
                })),
                nextId: 1,
            }
        }
        const state = stateRef.current

        useStorybookMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': (): [number, SpaceApi] => [
                    200,
                    {
                        ...initialSpace,
                        goals: state.goals.map((goal, index) => ({ ...goal, position: index })),
                    },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/goals/': async ({
                    request,
                }): Promise<[number, SpaceGoalApi | { detail: string }]> => {
                    const body = (await request.json()) as SpaceGoalCreateApi
                    if (state.goals.length >= MAX_GOALS_PER_SPACE) {
                        return [
                            400,
                            { detail: `A space holds at most ${MAX_GOALS_PER_SPACE} goals. Remove one first.` },
                        ]
                    }
                    const created: SpaceGoalApi = {
                        id: `99999999-9999-4999-8999-${String(state.nextId++).padStart(12, '0')}`,
                        text: body.text,
                        position: body.position ?? state.goals.length,
                        insight: buildMockGoalInsight(body.insight_short_id),
                    }
                    state.goals = [...state.goals, created].map((goal, index) => ({ ...goal, position: index }))
                    return [201, state.goals[state.goals.length - 1]]
                },
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': async ({
                    request,
                    params,
                }): Promise<[number, SpaceGoalApi | { detail: string }]> => {
                    const goalId = String(params.goal_id)
                    const body = (await request.json()) as PatchedSpaceGoalUpdateApi
                    const currentIndex = state.goals.findIndex((goal) => goal.id === goalId)
                    if (currentIndex < 0) {
                        return [404, { detail: 'Goal not found.' }]
                    }
                    const existing = state.goals[currentIndex]
                    const updated: SpaceGoalApi = {
                        ...existing,
                        text: body.text !== undefined ? body.text : existing.text,
                        insight:
                            body.insight_short_id !== undefined
                                ? buildMockGoalInsight(body.insight_short_id)
                                : existing.insight,
                    }
                    const remaining = state.goals.filter((goal) => goal.id !== goalId)
                    const targetIndex =
                        typeof body.position === 'number'
                            ? Math.max(0, Math.min(body.position, remaining.length))
                            : currentIndex
                    remaining.splice(targetIndex, 0, updated)
                    state.goals = remaining.map((goal, index) => ({ ...goal, position: index }))
                    return [200, state.goals[targetIndex]]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/goals/:goal_id/': ({ params }): [number, null] => {
                    const goalId = String(params.goal_id)
                    state.goals = state.goals
                        .filter((goal) => goal.id !== goalId)
                        .map((goal, index) => ({ ...goal, position: index }))
                    return [204, null]
                },
            },
        })

        return <Story />
    }
}

const meta: Meta<typeof SpaceOverviewTab> = {
    title: 'Scenes-App/Signals/Spaces/Overview tab',
    component: SpaceOverviewTab,
    args: {
        spaceId: SPACE_ID,
    },
    render: (args) => (
        <TooltipProvider>
            <div className="mx-auto w-full max-w-4xl px-4 py-4" data-quill>
                <SpaceOverviewTab {...args} />
            </div>
        </TooltipProvider>
    ),
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': ({ request }) => {
                    const search = new URL(request.url).searchParams
                    if (search.get('needs_you') === 'true') {
                        return [200, NEEDS_YOU_REPORTS]
                    }
                    return [200, RECENT_REPORTS]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, PROPOSED_SPECS],
                '/api/projects/:team_id/insights/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [MOCK_INSIGHT_RESULT] },
                ],
                '/api/environments/:team_id/insights/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [MOCK_INSIGHT_RESULT] },
                ],
            },
            post: {
                '/api/environments/:team_id/query/:kind/': () => [
                    200,
                    {
                        results: MOCK_INSIGHT_RESULT.result,
                        is_cached: true,
                        last_refresh: MOCK_INSIGHT_RESULT.last_refresh,
                    },
                ],
            },
        }),
        withStatefulSpaceGoals(POPULATED_SPACE),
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
            waitForSelector: '[data-attr="inbox-space-overview"]',
        },
    },
}
export default meta

type Story = StoryObj<typeof SpaceOverviewTab>

export const Populated: Story = {
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-recent-reports-list"]',
        },
    },
}

export const Empty: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, EMPTY_REPORTS],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, EMPTY_SPECS],
            },
        }),
        withStatefulSpaceGoals(EMPTY_SPACE),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-goals-empty"]',
        },
    },
}

export const Loading: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => new Promise(() => {}),
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => new Promise(() => {}),
                '/api/environments/:team_id/insights/': () => new Promise(() => {}),
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-needs-you-loading"]',
        },
    },
}

export const ErrorState: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [500, { detail: 'Server error' }],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [500, { detail: 'Server error' }],
                '/api/environments/:team_id/insights/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [MOCK_INSIGHT_RESULT] },
                ],
            },
            post: {
                '/api/environments/:team_id/query/:kind/': () => [
                    200,
                    {
                        results: MOCK_INSIGHT_RESULT.result,
                        is_cached: true,
                        last_refresh: MOCK_INSIGHT_RESULT.last_refresh,
                    },
                ],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-needs-you-error"]',
        },
    },
}

export const PopulatedPhoneWidth: Story = {
    render: (args) => (
        <TooltipProvider>
            <div className="w-full max-w-[390px] border border-border bg-background p-4" data-quill>
                <SpaceOverviewTab {...args} />
            </div>
        </TooltipProvider>
    ),
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-recent-reports-list"]',
        },
    },
}
