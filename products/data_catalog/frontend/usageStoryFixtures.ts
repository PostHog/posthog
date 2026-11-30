import type { MockResolverInfo } from '~/mocks/utils'

import type { SuggestedMetricApi, SuggestedMetricsPageApi, UsageSnapshotApi } from './generated/api.schemas'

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
// A scan drafts a name for each measure that it proposes, so each of these has a draft and a proposal.
const MORE_DRAFTED_MEASURES = [
    {
        name: 'checkout_completions',
        description: 'Orders that reach the end of checkout.',
        event: 'checkout completed',
    },
    { name: 'seat_additions', description: 'Seats that teams add to a subscription.', event: 'seat added' },
    { name: 'file_uploads', description: 'Files that members upload.', event: 'file uploaded' },
    { name: 'shared_links_created', description: 'Links that members create to share a file.', event: 'link shared' },
    { name: 'support_tickets_opened', description: 'Tickets that customers open.', event: 'ticket opened' },
    { name: 'export_runs', description: 'Data exports that members start.', event: 'export started' },
    { name: 'password_resets', description: 'Requests to reset a password.', event: 'password reset requested' },
    { name: 'dashboard_views', description: 'Views of a dashboard.', event: 'dashboard viewed' },
    { name: 'api_keys_created', description: 'API keys that members create.', event: 'api key created' },
    { name: 'onboarding_completions', description: 'Teams that finish onboarding.', event: 'onboarding completed' },
    { name: 'refund_requests', description: 'Refunds that customers request.', event: 'refund requested' },
].map((draft) => ({ ...draft, definition: `SELECT count() FROM events WHERE event = '${draft.event}'` }))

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
        adjusted_runs: [
            {
                metric_id: 'metric-2',
                read_metric_first: false,
                relation: 'serves',
                intent: 'How many teams signed up last week?',
                sql: "SELECT count() FROM events WHERE event = 'signup'",
                reasoning: 'Same event and aggregate.',
                occurred_at: '2026-10-20T12:00:00Z',
                session_id: 'session-1',
                is_scout: false,
            },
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
        uncovered: [
            {
                fingerprint_digest: 'digest-1',
                measure: "sum(properties.amount) on events where event = 'purchase'",
                outcome: 'uncovered',
                matched_metric_id: null,
                distinct_people: 7,
                views: 3,
                complexity: 2,
                priority: 0,
                built: 64,
                sample_sql: "SELECT sum(properties.amount) FROM events WHERE event = 'purchase'",
                draft_name: 'purchase_revenue',
                draft_description: 'Total purchase amount.',
                draft_definition: "SELECT sum(properties.amount) FROM events WHERE event = 'purchase'",
            },
            {
                fingerprint_digest: 'digest-slice',
                measure: "count() on events where event = 'signup' and properties.plan = 'pro'",
                outcome: 'slice',
                matched_metric_id: 'metric-1',
                distinct_people: 6,
                views: 3,
                complexity: 2,
                priority: 0,
                built: 40,
                sample_sql: "SELECT count() FROM events WHERE event = 'signup' AND properties.plan = 'pro'",
                draft_name: null,
                draft_description: null,
                draft_definition: null,
            },
            ...MORE_DRAFTED_MEASURES.map(({ name, description, event, definition }, index) => ({
                fingerprint_digest: `digest-${index + 2}`,
                measure: `count() on events where event = '${event}'`,
                outcome: 'uncovered' as const,
                matched_metric_id: null,
                distinct_people: 5,
                views: 3,
                complexity: 2,
                priority: 0,
                built: 30 - index,
                sample_sql: definition,
                draft_name: name,
                draft_description: description,
                draft_definition: definition,
            })),
        ],
        proposed_metrics: [
            {
                name: 'purchase_revenue',
                description: 'Total purchase amount across all customers.',
                definition: "SELECT sum(properties.amount) FROM events WHERE event = 'purchase'",
                measures: 2,
                people: 14,
                views: 40,
                complexity: 2,
                priority: 0,
                built: 212,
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
            },
            {
                name: 'trial_starts',
                description: 'How many teams start a trial.',
                definition: "SELECT count() FROM events WHERE event = 'trial started'",
                measures: 1,
                people: 1,
                views: 40,
                complexity: 2,
                priority: 0,
                built: 3,
                charts: [],
                other_charts: 0,
                surfaces: [],
                agents: { people: 1, sessions: 1, runs: 3 },
            },
            ...MORE_DRAFTED_MEASURES.map(({ name, description, definition }, index) => ({
                name,
                description,
                definition,
                measures: 1,
                people: 5,
                views: 3,
                complexity: 2,
                priority: 0,
                built: 30 - index,
                charts: [],
                other_charts: 0,
                surfaces: [],
                agents: null,
            })),
        ],
        failed_sections: [],
    },
}

export const PARTLY_FAILED_USAGE_SNAPSHOT: UsageSnapshotApi = {
    ...USAGE_SNAPSHOT,
    payload: {
        ...USAGE_SNAPSHOT.payload,
        adjusted_runs: null,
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

// The scan ranks the rows, so the fixture lists them in rank order.
export const SUGGESTED_METRICS: SuggestedMetricApi[] = [
    {
        ...SUGGESTION_DEFAULTS,
        key: 'proposal-purchase_revenue',
        name: 'purchase_revenue',
        description: 'Total purchase amount across all customers.',
        sql: "SELECT sum(properties.amount) FROM events WHERE event = 'purchase'",
        measures: 2,
        people: 14,
        views: 40,
        built: 212,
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
        key: 'proposal-trial_starts',
        name: 'trial_starts',
        description: 'How many teams start a trial.',
        sql: "SELECT count() FROM events WHERE event = 'trial started'",
        people: 1,
        views: 40,
        built: 3,
        agents: { people: 1, sessions: 1, runs: 3 },
    },
]

/** Answers the suggested metrics endpoint the way the server does: the rows that match the search, one page at a time. */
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
