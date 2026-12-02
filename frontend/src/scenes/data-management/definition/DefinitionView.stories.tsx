import { MOCK_SECOND_BASIC_USER } from 'lib/api.mock'

import { Meta, StoryObj } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'

const EVENT_DEFINITION_PATH = '/api/projects/:project_id/event_definitions/:id/'

const MOCK_EVENT_DEFINITION = {
    id: '1',
    name: 'order_placed',
    description: 'When a customer completes a checkout',
    tags: ['conversion', 'revenue'],
    last_seen_at: '2026-04-29T18:00:00Z',
    last_updated_at: '2026-04-29T18:00:00Z',
    created_at: '2025-01-01T00:00:00Z',
    updated_at: '2026-04-15T10:00:00Z',
    verified: true,
    verified_at: '2026-02-01T10:00:00Z',
    verified_by: { id: 1, first_name: 'Demo', email: 'demo@posthog.com' },
    hidden: false,
    primary_property: 'order_id',
    media_preview_urls: [],
    is_action: false,
    is_calculating: false,
    last_calculated_at: null,
    enforcement_mode: 'allow',
    post_to_slack: false,
    default_columns: [],
    owner: null,
    created_by: { id: 1, first_name: 'Demo', email: 'demo@posthog.com' },
}

const MOCK_METRICS = { query_usage_30_day: 12345 }

// 30 days ending on the story's mock date, so the last point is today.
const MOCK_QUERY_USAGE_DAILY = Array.from({ length: 30 }, (_, index) => ({
    date: new Date(Date.UTC(2026, 3, 1 + index)).toISOString().slice(0, 10),
    count: index === 29 ? 180 : 360 + ((index * 41) % 90) + (index % 7 < 5 ? 40 : -120),
}))

const MOCK_QUERY_USAGE = {
    total: MOCK_QUERY_USAGE_DAILY.reduce((sum, day) => sum + day.count, 0),
    previous_total: 9870,
    daily: MOCK_QUERY_USAGE_DAILY,
}

type MockHandler = ({ request }: { request: Request }) => [number, Record<string, unknown>]

const MOCK_EVENT_VOLUME_DAYS = MOCK_QUERY_USAGE_DAILY.map((day) => day.date)

/** Answers the events stat's two trends queries: the daily counts, and the compared 30-day totals. */
async function eventVolumeResponse({ request }: { request: Request }): Promise<[number, Record<string, unknown>]> {
    const body = await request.json()
    if (body.query?.kind !== 'TrendsQuery') {
        return [200, { results: [] }]
    }
    if (body.query.trendsFilter?.display === 'BoldNumber') {
        return [
            200,
            {
                results: [
                    { order: 0, compare_label: 'current', aggregated_value: 48210 },
                    { order: 1, compare_label: 'current', aggregated_value: 6120 },
                    { order: 0, compare_label: 'previous', aggregated_value: 44890 },
                    { order: 1, compare_label: 'previous', aggregated_value: 6480 },
                ],
            },
        ]
    }
    const events = MOCK_EVENT_VOLUME_DAYS.map((_, index) => (index === 29 ? 700 : 1500 + ((index * 67) % 400)))
    return [
        200,
        {
            results: [{ order: 0, days: MOCK_EVENT_VOLUME_DAYS, data: events }],
        },
    ]
}

/** Answers a definition retrieve, adding query usage when the request asks for it. */
function definitionResponse(
    definition: Record<string, unknown>,
    queryUsage: Record<string, unknown> = MOCK_QUERY_USAGE
): MockHandler {
    return ({ request }) => [
        200,
        new URL(request.url).searchParams.get('include') === 'query_usage'
            ? { ...definition, query_usage: queryUsage }
            : definition,
    ]
}

const MOCK_PROPERTY_DEFINITION = {
    id: '0190c3a1-1f2e-7000-8000-000000000001',
    name: 'plan_tier',
    description: 'Subscription tier at the time of the event',
    tags: [],
    is_numerical: false,
    property_type: 'String',
    type: 'event',
    group_type_index: null,
    updated_at: '2026-04-15T10:00:00Z',
    updated_by: null,
    verified: false,
    hidden: false,
}

const MOCK_USER = { id: 1, uuid: '0190c3a1-1f2e-7000-8000-0000000000aa', first_name: 'Demo', email: 'demo@posthog.com' }

function mockInsight(
    id: number,
    name: string,
    kind: 'TrendsQuery' | 'FunnelsQuery',
    dashboardIds: number[],
    lastViewedAt: string | null
): Record<string, unknown> {
    return {
        id,
        short_id: `ins${id}`,
        name,
        derived_name: null,
        description: null,
        query: { kind: 'InsightVizNode', source: { kind, series: [] } },
        dashboard_tiles: dashboardIds.map((dashboardId) => ({ id: id * 10 + dashboardId, dashboard_id: dashboardId })),
        created_by: MOCK_USER,
        created_at: '2026-01-10T09:00:00Z',
        last_modified_at: '2026-04-20T12:00:00Z',
        last_viewed_at: lastViewedAt,
        saved: true,
        tags: [],
    }
}

const MOCK_EVENT_INSIGHTS = [
    mockInsight(4, 'Orders placed per day', 'TrendsQuery', [1], '2026-04-28T09:00:00Z'),
    mockInsight(5, 'Checkout to order funnel', 'FunnelsQuery', [1, 3], '2026-04-21T11:15:00Z'),
    { ...mockInsight(6, 'Orders by country', 'TrendsQuery', [], null), created_by: null },
]

function mockReference(
    type: string,
    id: string,
    name: string,
    url: string,
    createdBy: Record<string, unknown> | null = MOCK_USER
): Record<string, unknown> {
    return { type, id, name, url, created_at: '2026-02-10T09:00:00Z', created_by: createdBy }
}

const MOCK_EVENT_REFERENCES = [
    mockReference('insight', 'ins4', 'Orders placed per day', '/insights/ins4'),
    mockReference('insight', 'ins5', 'Checkout to order funnel', '/insights/ins5'),
    mockReference('experiment', '12', 'One-page checkout', '/experiments/12'),
    mockReference('shared_metric', '3', 'Order conversion', '/experiments/shared-metrics/3'),
    mockReference('action', '7', 'Placed an order', '/data-management/actions/7', null),
    mockReference('cohort', '21', 'Repeat buyers', '/cohorts/21'),
    mockReference(
        'workflow',
        '0190c3a1-1f2e-7000-8000-000000000002',
        'Order confirmation email',
        '/workflows/0190c3a1-1f2e-7000-8000-000000000002/workflow'
    ),
    mockReference(
        'survey',
        '0190c3a1-1f2e-7000-8000-000000000003',
        'Checkout feedback',
        '/surveys/0190c3a1-1f2e-7000-8000-000000000003'
    ),
    // Destinations show in their own section, so the table leaves this one out.
    mockReference(
        'hog_function',
        '0190c3a1-1f2e-7000-8000-000000000004',
        'Post orders to Slack',
        '/functions/0190c3a1-1f2e-7000-8000-000000000004'
    ),
]

function insightsListMock(insights: Record<string, unknown>[]): Record<string, unknown> {
    return { count: insights.length, next: null, previous: null, results: insights }
}

function propertyQueryUsageDecorator(queryUsage: Record<string, unknown>): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/projects/:project_id/property_definitions/:id/': definitionResponse(
                MOCK_PROPERTY_DEFINITION,
                queryUsage
            ),
        },
    })
}

const meta: Meta = {
    component: App,
    title: 'Scenes-App/Data Management/Definition View',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-04-30',
        pageUrl: urls.eventDefinition(MOCK_EVENT_DEFINITION.id),
        featureFlags: [FEATURE_FLAGS.DEFINITION_USAGE_SECTION],
        // The event page's properties and matching-events loaders never settle because their endpoints are not mocked.
        testOptions: {
            waitForLoadersToDisappear: false,
            viewportWidths: ['narrow', 'medium', 'wide', 'superwide'],
        },
    },
    decorators: [
        mswDecorator({
            get: {
                [EVENT_DEFINITION_PATH]: definitionResponse(MOCK_EVENT_DEFINITION),
                '/api/projects/:project_id/event_definitions/:id/metrics/': MOCK_METRICS,
                '/api/projects/:project_id/event_definitions/primary_properties/': {
                    primary_properties: {},
                },
                '/api/projects/:project_id/object_media_previews/': [],
                '/api/projects/:project_id/experiments/': { count: 0, next: null, previous: null, results: [] },
                '/api/projects/:project_id/event_definitions/:id/references/': MOCK_EVENT_REFERENCES,
            },
            post: {
                '/api/environments/:team_id/query/:kind': eventVolumeResponse,
            },
        }),
    ],
}
export default meta

type Story = StoryObj<{}>

export const EventDefinitionMetadata: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:project_id/insights/': insightsListMock(MOCK_EVENT_INSIGHTS),
            },
        }),
    ],
}

const withOwner = mswDecorator({
    get: {
        [EVENT_DEFINITION_PATH]: definitionResponse({ ...MOCK_EVENT_DEFINITION, owner: MOCK_SECOND_BASIC_USER }),
    },
})

export const EventDefinitionWithOwner: Story = {
    decorators: [withOwner],
}

export const EventDefinitionEditWithOwner: Story = {
    parameters: { pageUrl: urls.eventDefinitionEdit(MOCK_EVENT_DEFINITION.id) },
    decorators: [withOwner],
}

export const PropertyDefinitionQueries: Story = {
    parameters: {
        pageUrl: urls.propertyDefinition(MOCK_PROPERTY_DEFINITION.id),
        testOptions: { waitForLoadersToDisappear: true },
    },
    decorators: [propertyQueryUsageDecorator(MOCK_QUERY_USAGE)],
}
