import { Meta, StoryObj } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import { ActivityTab } from '~/types'

import eventsQuery from './__mocks__/eventsQuery.json'

const meta: Meta = {
    component: App,
    title: 'Scenes-App/Events',
    decorators: [
        mswDecorator({
            post: {
                '/api/environments/:team_id/query/:kind': eventsQuery,
            },
        }),
    ],
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2023-01-28', // To stabilize relative dates
        pageUrl: urls.activity(ActivityTab.ExploreEvents),
    },
}
export default meta

type Story = StoryObj<{}>
export const EventExplorer: Story = {}

const LONG_URL =
    'https://app.example.com/project/settings/environment/replay/network-capture?tab=payloads&section=headers'
const URL_COLUMN = eventsQuery.columns.indexOf(
    'coalesce(properties.$current_url, properties.$screen_name) -- Url / Screen'
)

// Snapshotted at two widths: it guards the one-line URL cells and the borderless actions column.
export const QuillEventExplorer: Story = {
    decorators: [
        mswDecorator({
            post: {
                '/api/environments/:team_id/query/:kind': {
                    ...eventsQuery,
                    results: eventsQuery.results.map((row, index) =>
                        index === 0 ? row.map((value, column) => (column === URL_COLUMN ? LONG_URL : value)) : row
                    ),
                },
            },
        }),
    ],
    parameters: {
        featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV],
        testOptions: { viewportWidths: ['narrow', 'wide'], waitForSelector: '[data-attr="events-table-load-more"]' },
    },
}

export const QuillEventExplorerLoading: Story = {
    decorators: [mswDecorator({ post: { '/api/environments/:team_id/query/:kind': () => new Promise(() => {}) } })],
    parameters: {
        featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV],
        testOptions: {
            waitForLoadersToDisappear: false,
            // Inside the section, so the lazy chunk's own fallback does not satisfy it.
            waitForSelector: 'section[aria-label="Events"] [aria-label="Loading events"]',
            snapshotBrowsers: [],
        },
    },
}

export const QuillEventExplorerEmpty: Story = {
    decorators: [
        mswDecorator({
            post: { '/api/environments/:team_id/query/:kind': { ...eventsQuery, results: [], hasMore: false } },
        }),
    ],
    parameters: {
        featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV],
        testOptions: { waitForSelector: '[data-attr="events-empty-widen-date-range"]', snapshotBrowsers: [] },
    },
}
