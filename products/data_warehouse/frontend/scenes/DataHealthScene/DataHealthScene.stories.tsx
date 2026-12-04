import { Meta, StoryFn } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'

import { DataHealthScene } from './DataHealthScene'

const HEALTH_ISSUES = {
    count: 5,
    results: [
        {
            id: 's1',
            name: 'charges',
            type: 'external_data_sync',
            source_type: 'Stripe',
            sync_type: 'incremental',
            status: 'failed',
            error: 'Authentication failed: the API key was revoked',
            failed_at: '2026-12-03T22:10:00Z',
            url: '/data-warehouse/sources/managed-1',
        },
        {
            id: 's2',
            name: 'events',
            type: 'external_data_sync',
            source_type: 'Postgres',
            sync_type: 'full_refresh',
            status: 'billing_limit',
            error: 'Billing limit reached for this period',
            failed_at: '2026-12-02T06:00:00Z',
            url: '/data-warehouse/sources/managed-2',
        },
        {
            id: 'src1',
            name: 'Hubspot',
            type: 'source',
            source_type: 'Hubspot',
            status: 'failed',
            error: 'Connection refused',
            failed_at: '2026-12-01T09:00:00Z',
            url: '/data-warehouse/sources/managed-3',
        },
        {
            id: 'v1',
            name: 'orders_daily',
            type: 'materialized_view',
            status: 'failed',
            error: 'Unknown column "amount_usd"',
            failed_at: '2026-12-04T10:30:00Z',
            url: '/data-warehouse/view/v1',
        },
        {
            id: 'b1',
            name: 'Nightly S3 export',
            type: 'destination',
            status: 'failed',
            error: 'Access denied',
            failed_at: '2026-12-04T03:00:00Z',
            url: null,
        },
    ],
}

const ENDPOINTS = {
    count: 2,
    next: null,
    previous: null,
    results: [
        {
            id: 'e1',
            name: 'weekly_revenue',
            is_active: true,
            current_version: 3,
            materialization: {
                name: 'weekly_revenue',
                enabled: true,
                ready: false,
                can_materialize: true,
                status: 'Failed',
                error: 'Query exceeded the memory limit',
                last_materialized_at: '2026-12-02T12:00:00Z',
                saved_query_id: 'sq-e1',
            },
        },
        {
            id: 'e2',
            name: 'active_users',
            is_active: true,
            current_version: 1,
            materialization: {
                name: 'active_users',
                enabled: true,
                ready: true,
                can_materialize: true,
                status: 'Completed',
                error: '',
                last_materialized_at: '2026-12-04T11:00:00Z',
                saved_query_id: 'sq-e2',
            },
        },
    ],
}

const DESTINATIONS = {
    count: 2,
    next: null,
    previous: null,
    results: [
        {
            id: 'd1',
            name: 'Analytics Snowflake',
            type: 'Snowflake',
            is_posthog_warehouse: false,
            status: 'paused',
            latest_error: 'Insufficient privileges to operate on schema POSTHOG',
            latest_error_at: '2026-12-03T18:00:00Z',
            synced_sources: [],
            created_at: '2026-10-01T00:00:00Z',
            created_by: null,
            updated_at: null,
        },
        {
            id: 'd2',
            name: 'PostHog warehouse',
            type: 'PostHogWarehouse',
            is_posthog_warehouse: true,
            status: 'healthy',
            latest_error: null,
            latest_error_at: null,
            synced_sources: [],
            created_at: '2026-10-01T00:00:00Z',
            created_by: null,
            updated_at: null,
        },
    ],
}

const EMPTY_PAGE = { count: 0, next: null, previous: null, results: [] }

function mocks(health: object, endpoints: object, destinations: object): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/projects/:team_id/data_warehouse/data_health_issues/': health,
            '/api/projects/:team_id/endpoints/': endpoints,
            '/api/projects/:team_id/external_data_destinations/': destinations,
        },
    })
}

const meta: Meta<typeof DataHealthScene> = {
    title: 'Scenes-App/Data Warehouse/Data health',
    component: DataHealthScene,
    parameters: {
        layout: 'fullscreen',
        pageUrl: urls.dataHealth(),
        viewMode: 'story',
        mockDate: '2026-12-04T12:00:00Z',
        featureFlags: [FEATURE_FLAGS.DATA_HEALTH, FEATURE_FLAGS.WAREHOUSE_MULTI_DESTINATION],
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

const Template: StoryFn = () => <DataHealthScene />

export const Failing = Template.bind({})
Failing.parameters = {
    testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="data-health-section-destinations"]' },
}
Failing.decorators = [mocks(HEALTH_ISSUES, ENDPOINTS, DESTINATIONS)]

export const AllHealthy = Template.bind({})
AllHealthy.parameters = {
    testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="data-health-all-healthy"]' },
}
AllHealthy.decorators = [
    mocks({ count: 0, results: [] }, EMPTY_PAGE, { ...EMPTY_PAGE, results: [DESTINATIONS.results[1]] }),
]
