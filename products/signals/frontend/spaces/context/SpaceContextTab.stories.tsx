import type { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import {
    type PaginatedSpaceMemoryEntryListApi,
    type SpaceApi,
    type SpaceContextApi,
    type SpaceMemoryEntryApi,
    SpaceMemoryKindEnumApi,
    UserTypeEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { userEvent } from 'storybook/test'

import { SpaceContextTab } from './SpaceContextTab'

const SPACE_ID = '11111111-1111-4111-8111-111111111111'

const MOCK_SPACE: SpaceApi = {
    id: SPACE_ID,
    name: 'Checkout',
    description: 'Cart, payment form, and receipt emails.',
    collection_id: '22222222-2222-4222-8222-222222222222',
    collection_path: 'Checkout',
    context_notebook_short_id: 'nb-checkout',
    goals: [],
    counts: { open_reports: 4, scouts: 2, open_specs: 1 },
    created_by: null,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-04T15:00:00Z',
}

const MOCK_CONTEXT: SpaceContextApi = {
    notebook_short_id: 'nb-checkout',
    markdown: `## What this space is for
Cart, payment form, promo codes, and receipt emails for the self-serve web checkout.

## Where it lives
- Repository: \`example-org/storefront\` under \`apps/web/checkout/\`
- Key events: \`checkout_started\`, \`payment_submitted\`, \`order_completed\`

## What to ignore
Staging traffic from \`staging.example.com\` and internal synthetic monitors.

## Learned
- 2026-12-04: Safari private browsing hides Apple Pay on initial render; retry checks should compare against card-only conversion.`,
    version: 4,
    updated_at: '2026-12-05T09:30:00Z',
    updated_by: {
        id: 1,
        uuid: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        distinct_id: 'maya',
        first_name: 'Maya',
        last_name: 'Patel',
        email: 'maya@example.com',
        is_email_verified: true,
        type: UserTypeEnumApi.Human,
        hedgehog_config: null,
    },
}

const MOCK_MEMORY_PAGE_1: SpaceMemoryEntryApi[] = [
    {
        key: 'learned:apple-pay-safari-private-mode',
        content:
            'Apple Pay does not initialize in Safari private windows on iOS 18. Filter out private-mode sessions before flagging an Apple Pay drop.',
        kind: SpaceMemoryKindEnumApi.Learned,
        scout_name: 'checkout-funnel-scout',
        updated_at: '2026-12-05T08:45:00Z',
    },
    {
        key: 'learned:promo-code-rate-limit',
        content:
            'Validation endpoint returns HTTP 429 after 5 failed promo code attempts per minute. Expect short spikes during flash sales.',
        kind: SpaceMemoryKindEnumApi.Learned,
        scout_name: 'payment-errors-scout',
        updated_at: '2026-12-04T18:20:00Z',
    },
    {
        key: 'baseline:weekly-checkout-completion',
        content: '7-day median checkout completion sits at 66.8% on desktop and 58.2% on mobile web.',
        kind: SpaceMemoryKindEnumApi.Other,
        scout_name: 'checkout-funnel-scout',
        updated_at: '2026-12-05T06:00:00Z',
    },
    {
        key: 'cursor:stripe-webhook-audit',
        content: 'Checked webhook delivery logs through 2026-12-05T06:00:00Z; no dead-letter queue buildup.',
        kind: SpaceMemoryKindEnumApi.Other,
        scout_name: 'payment-errors-scout',
        updated_at: '2026-12-05T06:10:00Z',
    },
]

const MOCK_MEMORY_PAGE_2: SpaceMemoryEntryApi[] = [
    {
        key: 'learned:eu-vat-rounding',
        content:
            'EU VAT totals round per line item before summing; 1-cent display diffs against cart preview are expected.',
        kind: SpaceMemoryKindEnumApi.Learned,
        scout_name: 'payment-errors-scout',
        updated_at: '2026-12-03T14:15:00Z',
    },
]

const POPULATED_MEMORY_PAGE_1: PaginatedSpaceMemoryEntryListApi = {
    count: MOCK_MEMORY_PAGE_1.length + MOCK_MEMORY_PAGE_2.length,
    next: `/api/projects/997/signals/spaces/${SPACE_ID}/memory/?limit=20&offset=4`,
    previous: null,
    results: MOCK_MEMORY_PAGE_1,
}

const POPULATED_MEMORY_PAGE_2: PaginatedSpaceMemoryEntryListApi = {
    count: MOCK_MEMORY_PAGE_1.length + MOCK_MEMORY_PAGE_2.length,
    next: null,
    previous: `/api/projects/997/signals/spaces/${SPACE_ID}/memory/?limit=20&offset=0`,
    results: MOCK_MEMORY_PAGE_2,
}

const EMPTY_MEMORY_RESPONSE: PaginatedSpaceMemoryEntryListApi = {
    count: 0,
    next: null,
    previous: null,
    results: [],
}

const meta: Meta<typeof SpaceContextTab> = {
    title: 'Scenes-App/Signals/Spaces/Context tab',
    component: SpaceContextTab,
    args: {
        spaceId: SPACE_ID,
    },
    decorators: [
        (Story) => (
            <TooltipProvider>
                <div className="mx-auto max-w-4xl bg-background p-4" data-quill>
                    <Story />
                </div>
            </TooltipProvider>
        ),
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [200, MOCK_CONTEXT],
                '/api/projects/:team_id/signals/spaces/:id/memory/': ({ request }) => {
                    const offset = new URL(request.url).searchParams.get('offset')
                    return offset === '4' ? [200, POPULATED_MEMORY_PAGE_2] : [200, POPULATED_MEMORY_PAGE_1]
                },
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
            waitForSelector: '[data-attr="inbox-space-context-document"]',
        },
    },
}
export default meta

type Story = StoryObj<typeof SpaceContextTab>

export const Populated: Story = {}

const LONG_UNBROKEN_SCOUT_NAME =
    'checkout-funnel-conversion-monitoring-and-payment-gateway-latency-anomaly-detection-scout-with-a-very-long-unbroken-identifier-name-0123456789abcdefghijklmnopqrstuvwxyz-0123456789abcdefghijklmnopqr'

const LONG_NAME_CONTEXT: SpaceContextApi = {
    ...MOCK_CONTEXT,
    updated_by: {
        id: 2,
        uuid: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
        distinct_id: 'alexandra',
        first_name: '',
        last_name: '',
        email: 'alexandra.checkout.platform.reliability.engineering@long-organization-domain.example.com',
        is_email_verified: true,
        type: UserTypeEnumApi.Human,
        hedgehog_config: null,
    },
}

const LONG_NAME_MEMORY_PAGE_1: PaginatedSpaceMemoryEntryListApi = {
    ...POPULATED_MEMORY_PAGE_1,
    results: [
        {
            ...MOCK_MEMORY_PAGE_1[0],
            scout_name: LONG_UNBROKEN_SCOUT_NAME,
        },
        ...MOCK_MEMORY_PAGE_1.slice(1),
    ],
}

export const PopulatedPhoneWidth: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [200, LONG_NAME_CONTEXT],
                '/api/projects/:team_id/signals/spaces/:id/memory/': ({ request }) => {
                    const offset = new URL(request.url).searchParams.get('offset')
                    return offset === '4' ? [200, POPULATED_MEMORY_PAGE_2] : [200, LONG_NAME_MEMORY_PAGE_1]
                },
            },
        }),
    ],
    render: (args) => (
        <div className="w-full max-w-[360px] border border-border bg-background p-4">
            <SpaceContextTab {...args} />
        </div>
    ),
}

export const ScratchpadsExpanded: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [
                    200,
                    { ...MOCK_CONTEXT, updated_by: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/memory/': ({ request }) => {
                    const offset = new URL(request.url).searchParams.get('offset')
                    return offset === '4' ? [200, POPULATED_MEMORY_PAGE_2] : [200, POPULATED_MEMORY_PAGE_1]
                },
            },
        }),
    ],
    play: async ({ canvasElement }) => {
        const toggle = await waitFor(() => {
            const button = canvasElement.querySelector<HTMLButtonElement>(
                '[data-attr="inbox-space-context-scratchpads-toggle"]'
            )
            if (!button) {
                throw new Error('Scratchpads toggle not rendered yet')
            }
            return button
        })
        await userEvent.click(toggle)
        await waitFor(() => {
            if (!canvasElement.querySelector('[data-attr="inbox-space-context-scratchpads-list"]')) {
                throw new Error('Scratchpads list did not open')
            }
        })
    },
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-context-scratchpads-list"]',
        },
    },
}

export const Loading: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
                '/api/projects/:team_id/signals/spaces/:id/context/': () => new Promise(() => {}),
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => new Promise(() => {}),
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-context-loading"]',
        },
    },
}

export const Empty: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [200, { ...MOCK_CONTEXT, markdown: '' }],
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => [200, EMPTY_MEMORY_RESPONSE],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-context-empty"]',
        },
    },
}

export const ContextRestricted: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [
                    403,
                    {
                        type: 'authentication_error',
                        code: 'permission_denied',
                        detail: 'You do not have access to this notebook.',
                        attr: null,
                    },
                ],
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => [200, POPULATED_MEMORY_PAGE_1],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-context-restricted"]',
        },
    },
}

export const ErrorState: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACE],
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [
                    500,
                    {
                        type: 'server_error',
                        code: 'error',
                        detail: 'Could not read the context document right now.',
                        attr: null,
                    },
                ],
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => [
                    500,
                    {
                        type: 'server_error',
                        code: 'error',
                        detail: 'Could not load scout memory right now.',
                        attr: null,
                    },
                ],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-context-error"]',
        },
    },
}
