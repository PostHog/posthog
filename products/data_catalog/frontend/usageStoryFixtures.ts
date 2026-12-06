import type { MockResolverInfo } from '~/mocks/utils'

import type {
    MetricSuggestionApi,
    MetricSuggestionListApi,
    SuggestedMetricApi,
    SuggestedMetricsPageApi,
    UsageSnapshotApi,
} from './generated/api.schemas'

const MORE_METRICS = [
    'Activation rate',
    'Monthly revenue',
    'Failed payments',
    'Trial starts',
    'Churned teams',
    'Invites sent',
]
const MORE_TOPICS = [
    'Trial conversion',
    'Plan upgrades',
    'Team invitations',
    'Invoice questions',
    'Onboarding drop-off',
    'Churn risk',
]
// The scan drafts a name for each measure that it proposes, so each of these is a proposal row in the list.
const MORE_DRAFTED_MEASURES = [
    {
        name: 'checkoutCompletions',
        description: 'Orders that reach the end of checkout.',
        event: 'checkout completed',
    },
    { name: 'seatAdditions', description: 'Seats that teams add to a subscription.', event: 'seat added' },
    { name: 'fileUploads', description: 'Files that members upload.', event: 'file uploaded' },
    { name: 'sharedLinksCreated', description: 'Links that members create to share a file.', event: 'link shared' },
    { name: 'supportTicketsOpened', description: 'Tickets that customers open.', event: 'ticket opened' },
    { name: 'exportRuns', description: 'Data exports that members start.', event: 'export started' },
    { name: 'passwordResets', description: 'Requests to reset a password.', event: 'password reset requested' },
    { name: 'dashboardViews', description: 'Views of a dashboard.', event: 'dashboard viewed' },
    { name: 'apiKeysCreated', description: 'API keys that members create.', event: 'api key created' },
    { name: 'onboardingCompletions', description: 'Teams that finish onboarding.', event: 'onboarding completed' },
    { name: 'refundRequests', description: 'Refunds that customers request.', event: 'refund requested' },
].map((draft) => ({ ...draft, definition: `SELECT count() FROM events WHERE event = '${draft.event}'` }))

const PURCHASE_REVENUE_SOURCES: Pick<SuggestedMetricApi, 'charts' | 'other_charts' | 'surfaces' | 'agents'> = {
    charts: [
        {
            insight_short_id: 'abc123',
            insight_name: 'Revenue this month',
            dashboard_id: 7,
            dashboard_name: 'Company KPIs',
            people: 9,
        },
        {
            insight_short_id: 'def456',
            insight_name: 'Purchases by plan',
            dashboard_id: null,
            dashboard_name: null,
            people: 3,
        },
    ],
    other_charts: 2,
    surfaces: [{ product: 'sql_editor', people: 2, runs: 9 }],
    agents: { people: 6, sessions: 11, runs: 31 },
}

export const USAGE_SNAPSHOT: UsageSnapshotApi = {
    id: 'snapshot-1',
    status: 'done',
    error_message: '',
    window_start: '2026-10-01T06:00:00Z',
    window_end: '2026-10-29T06:00:00Z',
    judge_model: 'claude-opus-5-5',
    computed_at: '2026-10-29T07:12:00Z',
    created_at: '2026-10-29T06:00:00Z',
    hidden_topics: 0,
    payload: {
        metric_runs: [
            {
                metric_id: 'metric-1',
                direct_runs: { mcp: 40, posthog_ai: 25, slack: 10, posthog_code: 5 },
                direct_people: 12,
                scout_runs: 300,
            },
            {
                metric_id: 'metric-2',
                direct_runs: { posthog_ai: 6 },
                direct_people: 3,
                scout_runs: 0,
            },
            ...MORE_METRICS.map((_, index) => ({
                metric_id: `metric-${index + 3}`,
                direct_runs: { mcp: 5 - index },
                direct_people: 2,
                scout_runs: 0,
            })),
        ],
        topics: [
            {
                title: 'Weekly signups by plan',
                description: 'How many people sign up, split by plan.',
                session_count: 42,
                people: 11,
                coverage: { metric: 12, table: 5, nothing: 4 },
            },
            ...MORE_TOPICS.map((title, index) => ({
                title,
                description: '',
                session_count: 20 - index,
                people: 8 - index,
                coverage: { metric: 3, table: 2, nothing: 7 - index },
            })),
        ],
        table_sources: [
            { name: 'revenue_daily', sessions: 9, people: 7 },
            { name: 'accounts', sessions: 6, people: 4 },
        ],
        topic_sessions: { analysis: 62, lookup: 5, automation: 2, unclear: 1, unread: 0, coverage_unchecked: 0 },
        failed_sections: [],
    },
}

export const PARTLY_FAILED_USAGE_SNAPSHOT: UsageSnapshotApi = {
    ...USAGE_SNAPSHOT,
    payload: {
        ...USAGE_SNAPSHOT.payload,
        topics: null,
        topic_sessions: null,
        table_sources: null,
        failed_sections: [
            { section: 'adjusted_runs', reason: 'The judge model did not answer in time.' },
            { section: 'topics', reason: 'The embedding service refused the request.' },
        ],
    },
}

export const USAGE_STORY_METRICS = {
    results: [
        { id: 'metric-1', name: 'signups', display_name: 'Signups' },
        { id: 'metric-2', name: 'weekly_active_teams', display_name: 'Weekly active teams' },
        ...MORE_METRICS.map((name, index) => ({
            id: `metric-${index + 3}`,
            name: name.toLowerCase().replaceAll(' ', '_'),
            display_name: name,
        })),
    ],
    next: null,
}

const SUGGESTION_DEFAULTS = {
    measure: null,
    measures: 1,
    outcome: 'uncovered' as const,
    matched_metric_id: null,
    complexity: 2,
    priority: 0,
    charts: [],
    other_charts: 0,
    surfaces: [],
    agents: null,
}

export const SUGGESTED_METRICS: SuggestedMetricApi[] = [
    {
        ...SUGGESTION_DEFAULTS,
        key: 'proposal-purchaseRevenue',
        name: 'purchaseRevenue',
        description: 'Total purchase amount across all customers.',
        sql: "SELECT sum(properties.amount) FROM events WHERE event = 'purchase'",
        measures: 2,
        people: 14,
        views: 40,
        built: 212,
        ...PURCHASE_REVENUE_SOURCES,
    },
    {
        ...SUGGESTION_DEFAULTS,
        key: 'digest-slice',
        name: null,
        measure: "count() on events where event = 'signup' and properties.plan = 'pro'",
        description: '',
        sql: "SELECT count() FROM events WHERE event = 'signup' AND properties.plan = 'pro'",
        outcome: 'slice',
        matched_metric_id: 'metric-1',
        people: 6,
        views: 3,
        built: 40,
    },
    ...MORE_DRAFTED_MEASURES.map(({ name, description, definition }, index) => ({
        ...SUGGESTION_DEFAULTS,
        key: `proposal-${name}`,
        name,
        description,
        sql: definition,
        people: 5,
        views: 3,
        built: 30 - index,
    })),
    {
        ...SUGGESTION_DEFAULTS,
        key: 'proposal-trialStarts',
        name: 'trialStarts',
        description: 'How many teams start a trial.',
        sql: "SELECT count() FROM events WHERE event = 'trial started'",
        people: 1,
        views: 40,
        built: 3,
        agents: { people: 1, sessions: 1, runs: 3 },
    },
]

export function suggestedMetricsPage({ request }: MockResolverInfo): SuggestedMetricsPageApi {
    const params = new URL(request.url).searchParams
    const search = (params.get('search') ?? '').toLowerCase()
    const matching = SUGGESTED_METRICS.filter((row) =>
        [row.name, row.measure, row.description].some((text) => text?.toLowerCase().includes(search))
    )
    const offset = Number(params.get('offset') ?? 0)
    return {
        window_start: USAGE_SNAPSHOT.window_start,
        window_end: USAGE_SNAPSHOT.window_end,
        computed_at: USAGE_SNAPSHOT.computed_at,
        count: matching.length,
        results: matching.slice(offset, offset + Number(params.get('limit') ?? matching.length)),
        failure_reason: null,
    }
}

const suggestionId = (index: number): string => `00000000-0000-4000-8000-${String(index).padStart(12, '0')}`

const SUGGESTION_VARIANTS: MetricSuggestionApi[] = SUGGESTED_METRICS.flatMap(
    ({ name, sql, description, measures, people, views, built, complexity, priority, ...sources }, index) =>
        name
            ? [
                  {
                      id: suggestionId(index),
                      proposal: {
                          name,
                          description,
                          definition: sql,
                          measures,
                          people,
                          views,
                          built,
                          complexity,
                          priority,
                          charts: sources.charts,
                          other_charts: sources.other_charts,
                          surfaces: sources.surfaces,
                          agents: sources.agents,
                      },
                  },
              ]
            : []
)

// A run can draft several definitions under one name. The second one here subtracts refunds.
const NET_PURCHASE_REVENUE: MetricSuggestionApi = {
    id: suggestionId(SUGGESTED_METRICS.length),
    proposal: {
        ...SUGGESTION_VARIANTS[0].proposal,
        description: 'Purchase amount after refunds.',
        definition: "SELECT sum(properties.amount) - sum(properties.refund) FROM events WHERE event = 'purchase'",
        measures: 1,
        people: 4,
        views: 12,
        built: 37,
        charts: [],
        other_charts: 0,
        surfaces: [{ product: 'sql_editor', people: 4, runs: 37 }],
        agents: null,
    },
}

export const METRIC_SUGGESTIONS: MetricSuggestionListApi = {
    enabled: true,
    query_access: true,
    results: SUGGESTION_VARIANTS.map((variant, index) => ({
        name: variant.proposal.name,
        variants: index === 0 ? [variant, NET_PURCHASE_REVENUE] : [variant],
    })),
}
