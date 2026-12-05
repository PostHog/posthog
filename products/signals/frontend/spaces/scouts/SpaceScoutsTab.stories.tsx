import type { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'
import { type ComponentType, useRef } from 'react'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator, useStorybookMocks } from '~/mocks/browser'

import {
    type PaginatedSpaceListApi,
    type SignalScoutConfigApi,
    type SignalScoutRunSummaryApi,
    type SpaceApi,
    type SpaceScoutsAddApi,
    SpaceSetupStatusEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { userEvent } from 'storybook/test'

import { mockScoutConfigs } from '../../inbox/__mocks__/scoutConfigs'
import { ScoutSpaceNote } from './ScoutSpaceNote'
import { SpaceScoutsTab } from './SpaceScoutsTab'

const SPACE_ID = '11111111-1111-4111-8111-111111111111'
const OTHER_SPACE_ID = '22222222-2222-4222-8222-222222222222'
const DELETED_SPACE_ID = '99999999-9999-4999-8999-999999999999'

const MOCK_SPACES: SpaceApi[] = [
    {
        id: SPACE_ID,
        name: 'Checkout',
        description: 'Cart, payment form, and receipt emails.',
        collection_id: '33333333-3333-4333-8333-333333333333',
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-checkout',
        goals: [],
        counts: { open_reports: 4, scouts: 3, open_specs: 1 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
    },
    {
        id: OTHER_SPACE_ID,
        name: 'Mobile app',
        description: 'iOS and Android onboarding and crashes.',
        collection_id: '44444444-4444-4444-8444-444444444444',
        collection_path: 'Mobile app',
        context_notebook_short_id: 'nb-mobile',
        goals: [],
        counts: { open_reports: 1, scouts: 1, open_specs: 0 },
        created_by: null,
        created_at: '2026-12-02T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
    },
]

const SPACES_LIST_RESPONSE: PaginatedSpaceListApi = {
    count: MOCK_SPACES.length,
    next: null,
    previous: null,
    results: MOCK_SPACES,
}

const SPACE_SCOUTS: SignalScoutConfigApi[] = [
    {
        ...mockScoutConfigs[0],
        id: 'scout-checkout-errors',
        skill_name: 'signals-scout-checkout-errors',
        display_name: 'Checkout Error Tracking',
        run_interval_minutes: 60,
        last_run_at: '2026-12-05T11:15:00Z',
        space_id: SPACE_ID,
    },
    {
        ...mockScoutConfigs[1],
        id: 'scout-payment-funnel',
        skill_name: 'signals-scout-payment-funnel',
        display_name: 'Payment Funnel Drop-offs and Retry Spike Watcher',
        run_cron_schedule: '0 9 * * 1-5',
        last_run_at: '2026-12-05T09:00:00Z',
        space_id: SPACE_ID,
    },
    {
        ...mockScoutConfigs[0],
        id: 'scout-receipt-emails',
        skill_name: 'signals-scout-receipt-emails',
        display_name: 'Receipt Email Delivery',
        enabled: false,
        status: 'paused_by_user',
        run_interval_minutes: 1440,
        last_run_at: null,
        space_id: SPACE_ID,
    },
]

const ALL_PROJECT_SCOUTS: SignalScoutConfigApi[] = [
    ...SPACE_SCOUTS,
    {
        ...mockScoutConfigs[0],
        id: 'scout-web-vitals',
        skill_name: 'signals-scout-web-vitals',
        display_name: 'Web Vitals',
        run_interval_minutes: 360,
        space_id: null,
    },
    {
        ...mockScoutConfigs[1],
        id: 'scout-orphaned',
        skill_name: 'signals-scout-orphaned',
        display_name: 'Signup Conversion',
        run_interval_minutes: 1440,
        space_id: DELETED_SPACE_ID,
    },
    {
        ...mockScoutConfigs[0],
        id: 'scout-mobile-crashes',
        skill_name: 'signals-scout-mobile-crashes',
        display_name: 'Mobile Crash Monitor',
        run_interval_minutes: 60,
        space_id: OTHER_SPACE_ID,
    },
]

const LATEST_RUNS: SignalScoutRunSummaryApi[] = [
    {
        run_id: 'run-1',
        task_id: 'task-1',
        skill_name: 'signals-scout-checkout-errors',
        skill_version: 1,
        total_spend: null,
        status: 'completed',
        created_at: '2026-12-05T11:15:00Z',
        started_at: '2026-12-05T11:15:00Z',
        completed_at: '2026-12-05T11:18:00Z',
        emitted_count: 2,
        emitted_finding_ids: ['finding-1', 'finding-2'],
        emitted_report_ids: [],
        edited_report_ids: [],
        sent_message_count: 0,
        summary: 'Two new payment validation errors.',
        summary_lead: 'Two new payment validation errors.',
        error: null,
        failure_reason: null,
        metadata: {},
    },
    {
        run_id: 'run-2',
        task_id: 'task-2',
        skill_name: 'signals-scout-payment-funnel',
        skill_version: 1,
        total_spend: null,
        status: 'failed',
        created_at: '2026-12-05T09:00:00Z',
        started_at: '2026-12-05T09:00:00Z',
        completed_at: '2026-12-05T09:04:00Z',
        emitted_count: 0,
        emitted_finding_ids: [],
        emitted_report_ids: [],
        edited_report_ids: [],
        sent_message_count: 0,
        summary: '',
        summary_lead: '',
        error: 'Query timed out',
        failure_reason: 'Query timed out',
        metadata: {},
    },
]

const LONG_SPACE_ID = '55555555-5555-4555-8555-555555555555'
const LONG_SPACE_NAME =
    'Checkout, payments, subscriptions, tax calculation, invoicing, and receipt delivery reliability team'

function ScoutsStoryMocksDecorator(Story: ComponentType): JSX.Element {
    const stateRef = useRef<{ scouts: SignalScoutConfigApi[]; spaces: SpaceApi[] } | null>(null)
    if (!stateRef.current) {
        stateRef.current = {
            scouts: ALL_PROJECT_SCOUTS.map((scout) => ({ ...scout })),
            spaces: MOCK_SPACES.map((space) => ({ ...space, counts: { ...space.counts } })),
        }
    }
    const state = stateRef.current
    const syncSpaceCounts = (): void => {
        state.spaces = state.spaces.map((space) => ({
            ...space,
            counts: {
                ...space.counts,
                scouts: state.scouts.filter((scout) => scout.space_id === space.id).length,
            },
        }))
    }

    useStorybookMocks({
        get: {
            '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                const spaceId = new URL(request.url).searchParams.get('space_id')
                const matching = spaceId ? state.scouts.filter((scout) => scout.space_id === spaceId) : state.scouts
                return [200, matching]
            },
            '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, LATEST_RUNS],
            '/api/projects/:team_id/signals/spaces/': (): [number, PaginatedSpaceListApi] => [
                200,
                { count: state.spaces.length, next: null, previous: null, results: state.spaces },
            ],
            '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => {
                const found = state.spaces.find((space) => space.id === String(params.id))
                return found ? [200, found] : [404, { detail: 'Space not found.' }]
            },
            '/api/projects/:team_id/signals/spaces/setup/': () => [
                200,
                { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
            ],
        },
        post: {
            '/api/projects/:team_id/signals/spaces/:id/scouts/': async ({ request, params }) => {
                const targetSpaceId = String(params.id)
                const body = (await request.json()) as SpaceScoutsAddApi
                const scoutIds = new Set(body.scout_ids ?? [])
                state.scouts = state.scouts.map((scout) =>
                    scoutIds.has(scout.id) ? { ...scout, space_id: targetSpaceId } : scout
                )
                syncSpaceCounts()
                const updatedSpace = state.spaces.find((space) => space.id === targetSpaceId)
                return updatedSpace ? [200, updatedSpace] : [404, { detail: 'Space not found.' }]
            },
        },
        delete: {
            '/api/projects/:team_id/signals/spaces/:id/scouts/:scout_id/': ({ params }) => {
                const targetSpaceId = String(params.id)
                const scoutId = String(params.scout_id)
                const match = state.scouts.find((scout) => scout.id === scoutId && scout.space_id === targetSpaceId)
                if (!match) {
                    return [404, { detail: 'Scout is not in this space.' }]
                }
                state.scouts = state.scouts.map((scout) =>
                    scout.id === scoutId ? { ...scout, space_id: null } : scout
                )
                syncSpaceCounts()
                return [204, null]
            },
        },
    })

    return <Story />
}

const meta: Meta<typeof SpaceScoutsTab> = {
    title: 'Scenes-App/Signals/Spaces/Space scouts tab',
    component: SpaceScoutsTab,
    args: {
        spaceId: SPACE_ID,
    },
    decorators: [
        (Story) => (
            <TooltipProvider>
                <div className="bg-background" data-quill>
                    <Story />
                </div>
            </TooltipProvider>
        ),
        ScoutsStoryMocksDecorator,
    ],
    render: (args) => (
        <div className="@container/space-page mx-auto w-full max-w-4xl px-4 py-4">
            <SpaceScoutsTab {...args} />
        </div>
    ),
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
            waitForSelector: '[data-attr="inbox-space-scouts-tab"]',
        },
    },
}
export default meta

type Story = StoryObj<typeof SpaceScoutsTab>

export const Populated: Story = {
    parameters: {
        testOptions: {
            waitForSelector: 'text=Checkout Error Tracking',
        },
    },
}

export const Loading: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => new Promise(() => {}),
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => new Promise(() => {}),
                '/api/projects/:team_id/signals/spaces/': () => [200, SPACES_LIST_RESPONSE],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForLoadersToDisappear: false,
            waitForSelector: '[aria-label="Loading scouts"]',
        },
    },
}

export const Empty: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => [200, []],
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => [200, SPACES_LIST_RESPONSE],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-scouts-empty"]',
        },
    },
}

export const LoadError: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => [500, { detail: 'Internal error' }],
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => [200, SPACES_LIST_RESPONSE],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-scouts-error"]',
        },
    },
}

export const PhoneWidth: Story = {
    render: (args) => (
        <div className="@container/space-page w-full max-w-[360px] border border-border bg-background px-4 py-4">
            <SpaceScoutsTab {...args} />
        </div>
    ),
    parameters: {
        layout: 'fullscreen',
        testOptions: {
            waitForSelector: 'text=Checkout Error Tracking',
        },
    },
}

export const LongSpaceNameNotePhoneWidth: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    {
                        count: 1,
                        next: null,
                        previous: null,
                        results: [
                            {
                                ...MOCK_SPACES[0],
                                id: LONG_SPACE_ID,
                                name: LONG_SPACE_NAME,
                                collection_path: LONG_SPACE_NAME,
                            },
                        ],
                    },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        }),
    ],
    render: () => (
        <div className="flex w-full max-w-[360px] flex-col gap-3 border border-border bg-background px-4 py-3">
            <ScoutSpaceNote spaceId={LONG_SPACE_ID} />
        </div>
    ),
    parameters: {
        layout: 'fullscreen',
        testOptions: {
            waitForSelector: '[data-attr="scout-detail-space-link"]',
        },
    },
}

export const AddScoutDialogOpen: Story = {
    play: async ({ canvasElement }) => {
        const addButton = await waitFor(() => {
            const button = canvasElement.querySelector<HTMLButtonElement>('[data-attr="inbox-space-scouts-add"]')
            if (!button) {
                throw new Error('Add scout button not rendered yet')
            }
            return button
        })
        await userEvent.click(addButton)
        await waitFor(() => {
            if (!document.querySelector('[data-attr="inbox-space-add-scouts-other-spaces"]')) {
                throw new Error('Add scouts dialog options not rendered yet')
            }
        })
    },
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-add-scouts-other-spaces"]',
        },
    },
}
