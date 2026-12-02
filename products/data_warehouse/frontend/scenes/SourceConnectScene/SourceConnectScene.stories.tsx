import { Meta, StoryFn } from '@storybook/react'
import { combineUrl } from 'kea-router'

import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import type { MockSignature } from '~/mocks/utils'

import { SourceConnectScene } from './SourceConnectScene'

const field = (name: string, label: string, type = 'text'): Record<string, unknown> => ({
    name,
    label,
    type,
    required: true,
    placeholder: '',
})

const AVAILABLE_SOURCES = {
    Stripe: {
        name: 'Stripe',
        iconPath: '/static/services/stripe.png',
        caption: 'Connect your Stripe account to sync charges, customers, invoices and subscriptions into PostHog.',
        fields: [field('stripe_secret_key', 'API key', 'password')],
    },
    Supabase: {
        name: 'Supabase',
        iconPath: '/static/services/supabase.png',
        caption: 'Sync the tables in your Supabase Postgres database, such as users and orders.',
        fields: [field('host', 'Host'), field('user', 'User'), field('password', 'Password', 'password')],
    },
    Postgres: {
        name: 'Postgres',
        iconPath: '/static/services/postgres.png',
        caption: 'Sync the tables in your Postgres database.',
        fields: [
            field('host', 'Host'),
            field('port', 'Port', 'number'),
            field('database', 'Database'),
            field('user', 'User'),
            field('password', 'Password', 'password'),
        ],
    },
    Hubspot: {
        name: 'Hubspot',
        iconPath: '/static/services/hubspot.png',
        caption: 'Sync contacts, companies and deals from HubSpot.',
        fields: [],
    },
}

const detected = (type: string): Record<string, string> => ({
    kind: type,
    warehouse_source_type: type,
    first_seen_at: '2026-11-20T10:00:00Z',
    last_seen_at: '2026-11-24T10:00:00Z',
})

const page = (results: Record<string, unknown>[]): Record<string, unknown> => ({
    results,
    count: results.length,
    next: null,
    previous: null,
})

function mocks(detectedSources: MockSignature, connected: string[] = ['Hubspot']): ReturnType<typeof mswDecorator> {
    const sources = page(connected.map((type, id) => ({ id: String(id), source_type: type, schemas: [] })))
    return mswDecorator({
        get: {
            '/api/environments/:team_id/external_data_sources/wizard/': AVAILABLE_SOURCES,
            '/api/projects/:team_id/external_data_sources/wizard/': AVAILABLE_SOURCES,
            '/api/environments/:team_id/external_data_sources/': sources,
            '/api/projects/:team_id/external_data_sources/': sources,
            '/api/projects/:team_id/wizard/scans/detected_sources/': detectedSources,
        },
    })
}

const FOUND = [detected('Stripe'), detected('Supabase'), detected('Postgres'), detected('Hubspot')]

const meta: Meta<typeof SourceConnectScene> = {
    title: 'Scenes-App/Data Warehouse/Connect sources',
    component: SourceConnectScene,
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-11-24T12:00:00Z',
        pageUrl: urls.dataWarehouseSourceConnect(),
        // Rendered by its play function, without snapshots: no other scene shows this page.
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

const Template: StoryFn = () => (
    <div className="h-screen">
        <SourceConnectScene />
    </div>
)

export const FoundSources = Template.bind({})
FoundSources.decorators = [mocks(FOUND)]

export const AllConnected = Template.bind({})
AllConnected.decorators = [mocks([detected('Stripe'), detected('Hubspot')], ['Stripe', 'Hubspot'])]

export const NothingFound = Template.bind({})
NothingFound.decorators = [mocks([])]

export const CouldNotLoad = Template.bind({})
CouldNotLoad.decorators = [mocks(() => [500, { detail: 'Server error' }])]

export const Loading = Template.bind({})
Loading.decorators = [mocks(() => new Promise(() => {}))]
Loading.parameters = { testOptions: { waitForLoadersToDisappear: false, snapshotBrowsers: [] } }

export const SourceFormFromIndex = Template.bind({})
SourceFormFromIndex.decorators = [mocks(FOUND)]
SourceFormFromIndex.parameters = {
    pageUrl: combineUrl(urls.dataWarehouseSourceConnect('Postgres'), { return_to: 'index' }).url,
}

export const SourceFormFromAgentLink = Template.bind({})
SourceFormFromAgentLink.decorators = [mocks(FOUND)]
SourceFormFromAgentLink.parameters = {
    pageUrl: combineUrl(urls.dataWarehouseSourceConnect('Postgres'), { utm_source: 'mcp' }).url,
}
