import { Meta, StoryObj } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import type { QueryUsageApi } from '~/generated/core/api.schemas'
import { mswDecorator } from '~/mocks/browser'

const MOCK_PROPERTY_DEFINITIONS = {
    count: 5,
    next: null,
    previous: null,
    results: [
        {
            id: '1',
            name: '$browser',
            description: 'The browser used by the user',
            tags: ['web'],
            property_type: 'String',
            type: 1,
            verified: true,
        },
        {
            id: '2',
            name: '$os',
            description: 'The operating system of the user',
            tags: ['web'],
            property_type: 'String',
            type: 1,
            verified: true,
        },
        {
            id: '3',
            name: 'plan',
            description: 'User subscription plan',
            tags: ['billing'],
            property_type: 'String',
            type: 1,
            verified: false,
        },
        {
            id: '4',
            name: 'revenue',
            description: 'Revenue amount',
            tags: ['billing', 'revenue'],
            property_type: 'Numeric',
            type: 1,
            is_numerical: true,
            verified: false,
        },
        {
            id: '5',
            name: '$current_url',
            description: 'The current URL of the page',
            tags: [],
            property_type: 'String',
            type: 1,
            verified: true,
        },
    ],
}

// 30 days ending on the story's mock date.
const MOCK_DAYS = Array.from({ length: 30 }, (_, index) =>
    new Date(Date.UTC(2026, 2, 2 + index)).toISOString().slice(0, 10)
)

function mockQueryUsage(dailyCount: (index: number) => number): QueryUsageApi {
    const daily = MOCK_DAYS.map((date, index) => ({ date, count: dailyCount(index) }))
    return { total: daily.reduce((sum, day) => sum + day.count, 0), previous_total: null, daily }
}

const MOCK_QUERY_USAGE: Record<string, QueryUsageApi> = {
    '1': mockQueryUsage((index) => 300 + ((index * 53) % 120)),
    '2': mockQueryUsage((index) => 20 + (index % 5) * 6),
    '3': mockQueryUsage((index) => (index % 3 === 0 ? 4 : 0)),
    '4': mockQueryUsage(() => 0),
    '5': mockQueryUsage((index) => 90 + (index % 4) * 10),
}

const MOCK_EXAMPLE_VALUES: Record<string, string[]> = {
    '1': ['Chrome', 'Firefox', 'Safari'],
    '2': ['Android', 'Mac OS X', 'Windows'],
    '3': ['enterprise', 'free', 'pro'],
    '4': ['12.5', '49', '99.99'],
    '5': ['https://example.com/', 'https://example.com/pricing', 'https://example.com/signup'],
}

const meta: Meta = {
    component: App,
    title: 'Scenes-App/Data Management/Property Definitions',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-03-31',
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/property_definitions/': ({ request }) => {
                    const searchParams = new URL(request.url).searchParams
                    const verified = searchParams.get('verified')
                    let results: Record<string, any>[] = MOCK_PROPERTY_DEFINITIONS.results

                    if (verified === 'true') {
                        results = results.filter((p) => p.verified === true)
                    } else if (verified === 'false') {
                        results = results.filter((p) => !p.verified)
                    }

                    const ordering = searchParams.get('ordering')
                    const includes = searchParams.get('include')?.split(',') ?? []
                    if (includes.includes('query_usage') || ordering) {
                        results = results.map((p) => ({ ...p, query_usage: MOCK_QUERY_USAGE[p.id] }))
                    }
                    if (includes.includes('example_values')) {
                        results = results.map((p) => ({ ...p, example_values: MOCK_EXAMPLE_VALUES[p.id] ?? [] }))
                    }
                    if (ordering) {
                        const direction = ordering.startsWith('-') ? -1 : 1
                        results = [...results].sort(
                            (a, b) =>
                                direction * (a.query_usage.total - b.query_usage.total) || a.name.localeCompare(b.name)
                        )
                    }

                    return [200, { ...MOCK_PROPERTY_DEFINITIONS, results, count: results.length }]
                },
            },
        }),
    ],
}
export default meta

type Story = StoryObj<{}>

export const Default: Story = {
    parameters: {
        pageUrl: urls.propertyDefinitions(),
    },
}

export const FilteredVerifiedOnly: Story = {
    parameters: {
        pageUrl: urls.propertyDefinitions() + '?verified=true',
    },
}

export const FilteredUnverifiedOnly: Story = {
    parameters: {
        pageUrl: urls.propertyDefinitions() + '?verified=false',
    },
}

export const SortedByQueryUsage: Story = {
    parameters: {
        pageUrl: urls.propertyDefinitions() + '?ordering=-query_usage',
        featureFlags: [FEATURE_FLAGS.DEFINITION_USAGE_SECTION],
        testOptions: { snapshotBrowsers: [] },
    },
}
