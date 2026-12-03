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

export const QuillEventExplorer: Story = {
    parameters: {
        featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV],
        testOptions: { viewportWidths: ['narrow', 'wide'], waitForSelector: '[data-attr="events-table-load-more"]' },
    },
}

export const QuillEventExplorerLoading: Story = {
    decorators: [mswDecorator({ post: { '/api/environments/:team_id/query/:kind': () => new Promise(() => {}) } })],
    parameters: {
        featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV],
        testOptions: { waitForLoadersToDisappear: false, waitForSelector: '[aria-label="Loading events"]' },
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
        testOptions: { waitForSelector: '[data-attr="events-empty-widen-date-range"]' },
    },
}
