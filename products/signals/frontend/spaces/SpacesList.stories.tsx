import type { Meta, StoryObj } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import {
    type PaginatedSpaceListApi,
    type SpaceApi,
    SpaceSetupStatusEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { SpacesList } from './SpacesList'

const MOCK_SPACES: SpaceApi[] = [
    {
        id: '11111111-1111-4111-8111-111111111111',
        name: 'Checkout',
        description: 'Cart, payment form, and receipt emails.\nKeep conversion steady across web and mobile web.',
        collection_id: '22222222-2222-4222-8222-222222222222',
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-checkout',
        goals: [],
        counts: { open_reports: 4, scouts: 2, open_specs: 1 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
    },
    {
        id: '33333333-3333-4333-8333-333333333333',
        name: 'Mobile app',
        description: 'iOS and Android onboarding, push notifications, and crash-free sessions.',
        collection_id: '44444444-4444-4444-8444-444444444444',
        collection_path: 'Mobile app',
        context_notebook_short_id: 'nb-mobile',
        goals: [],
        counts: { open_reports: 1, scouts: 3, open_specs: 2 },
        created_by: null,
        created_at: '2026-12-02T11:30:00Z',
        updated_at: '2026-12-05T09:15:00Z',
    },
    {
        id: '55555555-5555-4555-8555-555555555555',
        name: 'Website',
        description: 'Docs, pricing page, and signup funnel.',
        collection_id: '66666666-6666-4666-8666-666666666666',
        collection_path: 'Website',
        context_notebook_short_id: 'nb-web',
        goals: [],
        counts: { open_reports: 0, scouts: 1, open_specs: 0 },
        created_by: null,
        created_at: '2026-12-03T08:00:00Z',
        updated_at: '2026-12-05T10:00:00Z',
    },
]

const POPULATED_RESPONSE: PaginatedSpaceListApi = {
    count: MOCK_SPACES.length,
    next: null,
    previous: null,
    results: MOCK_SPACES,
}

const EMPTY_RESPONSE: PaginatedSpaceListApi = {
    count: 0,
    next: null,
    previous: null,
    results: [],
}

const meta: Meta<typeof SpacesList> = {
    title: 'Scenes-App/Signals/Spaces/Spaces list',
    component: SpacesList,
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [200, POPULATED_RESPONSE],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/file_system/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
            },
        }),
    ],
    parameters: {
        layout: 'padded',
        mockDate: '2026-12-05 12:00:00',
        featureFlags: {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
            [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
        },
        testOptions: {
            snapshotBrowsers: [],
            waitForSelector: '[data-attr="inbox-spaces-list"]',
        },
    },
}
export default meta

type Story = StoryObj<typeof SpacesList>

export const Populated: Story = {
    parameters: {
        testOptions: {
            waitForSelector: 'text=Checkout',
        },
    },
}

export const Empty: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [200, EMPTY_RESPONSE],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/file_system/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: 'text=No spaces yet',
        },
    },
}

export const PopulatedPhoneWidth: Story = {
    render: () => (
        <div className="w-full max-w-[390px] border border-border bg-background">
            <SpacesList />
        </div>
    ),
    parameters: {
        testOptions: {
            waitForSelector: 'text=Checkout',
        },
    },
}
