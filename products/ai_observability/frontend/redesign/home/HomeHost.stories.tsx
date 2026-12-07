import type { Meta, StoryObj } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'

import { makePersonListPage, PEOPLE_URL } from '../people/testFixtures'
import { traceCellsMocks } from '../traces/testFixtures'
import {
    EVALS_OVERVIEW,
    LATEST_CLUSTER_RUN,
    LATEST_CLUSTER_RUN_NOT_SET_UP,
    METRICS,
    RANGE_TOO_LONG_DETAIL,
    TO_REVIEW_PAGE,
} from './homeFixtures'
import { HomeHost } from './HomeHost'

const METRICS_URL = '/api/projects/:team_id/ai_observability/traces/metrics/'
const DASHBOARDS_URL = '/api/projects/:team_id/dashboards/'
const TRACES_URL = '/api/projects/:team_id/ai_observability/traces/'
const EVALS_OVERVIEW_URL = '/api/projects/:team_id/evaluations/overview/'
const LATEST_RUN_URL = '/api/projects/:team_id/ai_observability/cluster_runs/latest/'
const DASHBOARDS = { count: 1, results: [{ id: 42, name: 'LLM analytics' }] }

const PEOPLE = makePersonListPage(['0192f3c9-0000-7000-8000-000000000001', '0192f3c9-0000-7000-8000-000000000002'])

const meta: Meta<typeof HomeHost> = {
    title: 'Scenes-App/AI observability/Home/Home host',
    component: HomeHost,
    decorators: [mswDecorator({})],
    parameters: {
        msw: {
            mocks: {
                get: {
                    [METRICS_URL]: METRICS,
                    [DASHBOARDS_URL]: DASHBOARDS,
                    [PEOPLE_URL]: PEOPLE,
                    [TRACES_URL]: TO_REVIEW_PAGE,
                    [EVALS_OVERVIEW_URL]: EVALS_OVERVIEW,
                    [LATEST_RUN_URL]: LATEST_CLUSTER_RUN,
                },
                post: traceCellsMocks(),
            },
        },
        mockDate: '2026-11-19',
        pageUrl: urls.aiObservabilityDashboard(),
        featureFlags: [FEATURE_FLAGS.AI_OBSERVABILITY_NAV_REDESIGN],
        testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="home-tile-traces"]' },
    },
}
export default meta

type Story = StoryObj<typeof HomeHost>

export const Loaded: Story = {}

export const RangeTooLong: Story = {
    parameters: {
        msw: {
            mocks: {
                get: {
                    [METRICS_URL]: () => [422, { detail: RANGE_TOO_LONG_DETAIL, code: 'range_too_long' }],
                    [DASHBOARDS_URL]: DASHBOARDS,
                    [PEOPLE_URL]: PEOPLE,
                    [TRACES_URL]: TO_REVIEW_PAGE,
                    [EVALS_OVERVIEW_URL]: EVALS_OVERVIEW,
                    [LATEST_RUN_URL]: LATEST_CLUSTER_RUN,
                },
                post: traceCellsMocks(),
            },
        },
        testOptions: { snapshotBrowsers: [], waitForSelector: 'text=too long to compute' },
    },
}

export const NothingToReview: Story = {
    parameters: {
        msw: {
            mocks: {
                get: {
                    [METRICS_URL]: METRICS,
                    [DASHBOARDS_URL]: DASHBOARDS,
                    [PEOPLE_URL]: PEOPLE,
                    [TRACES_URL]: { ...TO_REVIEW_PAGE, items: [] },
                    [EVALS_OVERVIEW_URL]: EVALS_OVERVIEW,
                    [LATEST_RUN_URL]: LATEST_CLUSTER_RUN,
                },
            },
        },
        testOptions: { snapshotBrowsers: [], waitForSelector: 'text=Nothing to review in this range' },
    },
}

export const ToReviewFailed: Story = {
    parameters: {
        msw: {
            mocks: {
                get: {
                    [METRICS_URL]: METRICS,
                    [DASHBOARDS_URL]: DASHBOARDS,
                    [PEOPLE_URL]: PEOPLE,
                    [TRACES_URL]: () => [500, { detail: 'boom' }],
                    [EVALS_OVERVIEW_URL]: EVALS_OVERVIEW,
                    [LATEST_RUN_URL]: LATEST_CLUSTER_RUN,
                },
            },
        },
        testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="home-to-review-retry"]' },
    },
}

export const EvalsNoAccess: Story = {
    parameters: {
        msw: {
            mocks: {
                get: {
                    [METRICS_URL]: METRICS,
                    [DASHBOARDS_URL]: DASHBOARDS,
                    [PEOPLE_URL]: PEOPLE,
                    [TRACES_URL]: TO_REVIEW_PAGE,
                    [EVALS_OVERVIEW_URL]: () => [403, { detail: 'You do not have access to evaluations.' }],
                    [LATEST_RUN_URL]: LATEST_CLUSTER_RUN,
                },
                post: traceCellsMocks(),
            },
        },
        testOptions: { snapshotBrowsers: [], waitForSelector: "text=You don't have access to evals" },
    },
}

export const TopicsNotSetUp: Story = {
    parameters: {
        msw: {
            mocks: {
                get: {
                    [METRICS_URL]: METRICS,
                    [DASHBOARDS_URL]: DASHBOARDS,
                    [PEOPLE_URL]: PEOPLE,
                    [TRACES_URL]: TO_REVIEW_PAGE,
                    [EVALS_OVERVIEW_URL]: EVALS_OVERVIEW,
                    [LATEST_RUN_URL]: LATEST_CLUSTER_RUN_NOT_SET_UP,
                },
                post: traceCellsMocks(),
            },
        },
        testOptions: { snapshotBrowsers: [], waitForSelector: 'text=Set up clusters' },
    },
}
