import { Meta, StoryObj } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'

import type { QueryUsageApi } from 'products/event_definitions/frontend/generated/api.schemas'

const MOCK_EVENT_DEFINITIONS = {
    count: 5,
    next: null,
    previous: null,
    results: [
        {
            id: '1',
            name: '$pageview',
            description: 'When a user loads a page',
            tags: ['web', 'core'],
            last_seen_at: '2026-03-30T12:00:00Z',
            created_at: '2025-01-01T00:00:00Z',
            verified: true,
            verified_at: '2026-01-15T10:00:00Z',
            verified_by: 'user1',
        },
        {
            id: '2',
            name: '$autocapture',
            description: 'Automatically captured user interactions',
            tags: ['web'],
            last_seen_at: '2026-03-29T08:00:00Z',
            created_at: '2025-01-01T00:00:00Z',
            verified: true,
            verified_at: '2026-02-01T10:00:00Z',
            verified_by: 'user1',
        },
        {
            id: '3',
            name: 'sign_up',
            description: 'When a user signs up',
            tags: ['conversion'],
            last_seen_at: '2026-03-28T15:00:00Z',
            created_at: '2025-02-01T00:00:00Z',
            verified: false,
        },
        {
            id: '4',
            name: 'purchase_completed',
            description: 'When a user completes a purchase',
            tags: ['revenue', 'conversion'],
            last_seen_at: '2026-03-25T10:00:00Z',
            created_at: '2025-03-01T00:00:00Z',
            verified: false,
            hidden: true,
            scheduled_deletion_at: '2026-03-31T14:00:00Z',
        },
        {
            id: '5',
            name: '$identify',
            description: 'When a user is identified',
            tags: [],
            last_seen_at: '2026-03-31T09:00:00Z',
            created_at: '2025-01-01T00:00:00Z',
            verified: true,
            verified_at: '2026-03-01T10:00:00Z',
            verified_by: 'user2',
        },
    ],
}

// 30 days ending on the story's mock date, so the last bar is today.
const MOCK_DAYS = Array.from({ length: 30 }, (_, index) => {
    const day = new Date(Date.UTC(2026, 2, 2 + index))
    return day.toISOString().slice(0, 10)
})

function mockQueryUsage(dailyCounts: (index: number) => number): QueryUsageApi {
    const daily = MOCK_DAYS.map((date, index) => ({ date, count: dailyCounts(index) }))
    return { total: daily.reduce((sum, day) => sum + day.count, 0), previous_total: null, daily, tracked_since: null }
}

const MOCK_QUERY_USAGE: Record<string, QueryUsageApi | null> = {
    '1': mockQueryUsage((index) => 1200 + ((index * 37) % 400)),
    '2': mockQueryUsage((index) => (index % 7 < 5 ? 40 + index : 4)),
    '3': mockQueryUsage((index) => (index > 20 ? 3 : 0)),
    '4': mockQueryUsage(() => 0),
    // The counts timed out for this row.
    '5': null,
}

const meta: Meta = {
    component: App,
    title: 'Scenes-App/Data Management/Event Definitions',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-03-31',
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/event_definitions/': ({ request }) => {
                    const searchParams = new URL(request.url).searchParams
                    const verified = searchParams.get('verified')
                    let results: Record<string, any>[] = MOCK_EVENT_DEFINITIONS.results

                    if (verified === 'true') {
                        results = results.filter((e) => e.verified === true)
                    } else if (verified === 'false') {
                        results = results.filter((e) => !e.verified)
                    }

                    if (searchParams.get('include') === 'query_usage') {
                        results = results.map((e) => ({ ...e, query_usage: MOCK_QUERY_USAGE[e.id] }))
                    }

                    return [200, { ...MOCK_EVENT_DEFINITIONS, results, count: results.length }]
                },
            },
        }),
    ],
}
export default meta

type Story = StoryObj<{}>

export const Default: Story = {
    parameters: {
        pageUrl: urls.eventDefinitions(),
    },
}

export const FilteredVerifiedOnly: Story = {
    parameters: {
        pageUrl: urls.eventDefinitions() + '?verified=true',
    },
}

export const FilteredUnverifiedOnly: Story = {
    parameters: {
        pageUrl: urls.eventDefinitions() + '?verified=false',
    },
}

export const WithQueryUsage: Story = {
    parameters: {
        pageUrl: urls.eventDefinitions(),
        featureFlags: [FEATURE_FLAGS.DEFINITION_USAGE_SECTION],
        testOptions: { snapshotBrowsers: [] },
    },
}
