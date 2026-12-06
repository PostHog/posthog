import type { Decorator, Meta, StoryObj } from '@storybook/react'
import { useMemo } from 'react'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'

import { useStorybookMocks } from '~/mocks/browser'

import {
    type PaginatedSpaceSpecListApi,
    type PatchedSpaceSpecUpdateApi,
    SignalReportStatusEnumApi,
    SignalSpaceSpecStateEnumApi,
    type SpaceApi,
    type SpaceSpecApi,
    type SpaceSpecCreateApi,
    type SpaceSpecDetailApi,
    SpaceSpecProposerKindEnumApi,
    type UserBasicApi,
    UserTypeEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { inboxSpaceSpecUrl, inboxSpaceUrl } from '../spaceUrls'
import { SpaceSpecsTab } from './SpaceSpecsTab'

const SPACE_ID = '11111111-1111-4111-8111-111111111111'
const SPEC_PROPOSED_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
const SPEC_DRAFT_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
const SPEC_READY_ID = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
const SPEC_BUILDING_ID = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
const SPEC_DONE_ID = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee'
const SPEC_DISMISSED_ID = 'ffffffff-ffff-4fff-8fff-ffffffffffff'

const MOCK_SPACE: SpaceApi = {
    id: SPACE_ID,
    name: 'Checkout',
    description: 'Cart, payment form, and receipt emails.',
    collection_id: '22222222-2222-4222-8222-222222222222',
    collection_path: 'Checkout',
    context_notebook_short_id: 'nb-checkout',
    goals: [],
    counts: { open_reports: 4, scouts: 2, open_specs: 4 },
    created_by: null,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-05T10:00:00Z',
}

const OWNER_ALEX: UserBasicApi = {
    id: 1,
    uuid: '10101010-1010-4010-8010-101010101010',
    distinct_id: 'alex-distinct',
    type: UserTypeEnumApi.Human,
    first_name: 'Alex',
    last_name: 'Rivera',
    email: 'alex@example.com',
    is_email_verified: true,
    hedgehog_config: null,
}

const OWNER_SAM: UserBasicApi = {
    id: 2,
    uuid: '20202020-2020-4020-8020-202020202020',
    distinct_id: 'sam-distinct',
    type: UserTypeEnumApi.Human,
    first_name: 'Sam',
    last_name: 'Patel',
    email: 'sam@example.com',
    is_email_verified: true,
    hedgehog_config: null,
}

const SPEC_DETAILS_BY_ID: Record<string, SpaceSpecDetailApi> = {
    [SPEC_PROPOSED_ID]: {
        id: SPEC_PROPOSED_ID,
        title: 'Retry transient 3DS timeouts before showing a card decline error',
        state: SignalSpaceSpecStateEnumApi.Proposed,
        owner: null,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Scout, name: 'signals-scout-errors' },
        evidence: [
            {
                report_id: '90000001-0000-4000-8000-000000000001',
                title: '3DS challenge timeout on iOS Safari',
                status: SignalReportStatusEnumApi.Ready,
            },
            {
                report_id: '90000002-0000-4000-8000-000000000002',
                title: 'Elevated checkout abandonment on EU cards',
                status: SignalReportStatusEnumApi.InProgress,
            },
        ],
        evidence_count: 2,
        notebook_short_id: 'nb-3ds-retry',
        body_version: 2,
        created_at: '2026-12-05T09:30:00Z',
        updated_at: '2026-12-05T09:30:00Z',
        body_markdown: `## Problem

Two reports this week point at 3DS challenge timeouts on mobile Safari showing a generic card decline message before the bank responds.

## Proposed change

- Wait up to 20 seconds before timing out the challenge frame.
- Retry the status poll once with jitter when the network returns a 504.
- Show a specific message asking the buyer to retry verification instead of blaming the card.

## Acceptance criteria

- No duplicate payment intents created on retry.
- Checkout completion rate on EU mobile Safari recovers to baseline.`,
    },
    [SPEC_DRAFT_ID]: {
        id: SPEC_DRAFT_ID,
        title: 'Preserve promo code across currency switches',
        state: SignalSpaceSpecStateEnumApi.Draft,
        owner: OWNER_ALEX,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Person, name: 'Alex Rivera' },
        evidence: [
            {
                report_id: '90000003-0000-4000-8000-000000000003',
                title: 'Promo code cleared when changing billing country',
                status: SignalReportStatusEnumApi.Candidate,
            },
        ],
        evidence_count: 1,
        notebook_short_id: 'nb-promo-code',
        body_version: 4,
        created_at: '2026-12-04T14:00:00Z',
        updated_at: '2026-12-04T18:00:00Z',
        body_markdown: `## Problem

Changing the billing country reloads pricing in the new currency and drops any applied promo code from checkout state.

## Proposed change

- Re-validate the active promo code against the new currency before clearing it.
- Keep the code applied when valid, and show an inline note only when the discount is currency-restricted.`,
    },
    [SPEC_READY_ID]: {
        id: SPEC_READY_ID,
        title: 'Idempotency key on express checkout submit',
        state: SignalSpaceSpecStateEnumApi.Ready,
        owner: OWNER_SAM,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Person, name: 'Sam Patel' },
        evidence: [
            {
                report_id: '90000004-0000-4000-8000-000000000004',
                title: 'Duplicate charge attempts on double tap',
                status: SignalReportStatusEnumApi.Ready,
            },
        ],
        evidence_count: 1,
        notebook_short_id: 'nb-idempotency',
        body_version: 3,
        created_at: '2026-12-03T11:00:00Z',
        updated_at: '2026-12-04T09:00:00Z',
        body_markdown: `## Scope

Generate a client-side idempotency key per checkout session and pass it on express checkout submit so double taps reuse the pending intent.`,
    },
    [SPEC_BUILDING_ID]: {
        id: SPEC_BUILDING_ID,
        title: 'Surface Apple Pay availability before address step',
        state: SignalSpaceSpecStateEnumApi.Building,
        owner: OWNER_ALEX,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Scout, name: 'signals-scout-funnels' },
        evidence: [],
        evidence_count: 0,
        notebook_short_id: 'nb-apple-pay',
        body_version: 1,
        created_at: '2026-12-02T16:00:00Z',
        updated_at: '2026-12-03T10:00:00Z',
        body_markdown: `## Summary

Show the Apple Pay express button above the shipping address form on supported Safari devices so buyers can skip manual address entry.`,
    },
    [SPEC_DONE_ID]: {
        id: SPEC_DONE_ID,
        title: 'Add receipt resend action to confirmation screen',
        state: SignalSpaceSpecStateEnumApi.Done,
        owner: OWNER_SAM,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Person, name: 'Sam Patel' },
        evidence: [],
        evidence_count: 0,
        notebook_short_id: 'nb-receipt-resend',
        body_version: 5,
        created_at: '2026-11-28T08:00:00Z',
        updated_at: '2026-12-01T15:00:00Z',
        body_markdown: `## Summary

Added a resend receipt button to the order confirmation screen with a 60-second cooldown.`,
    },
    [SPEC_DISMISSED_ID]: {
        id: SPEC_DISMISSED_ID,
        title: 'Show animated confetti on receipt load',
        state: SignalSpaceSpecStateEnumApi.Dismissed,
        owner: null,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Scout, name: 'signals-scout-funnels' },
        evidence: [],
        evidence_count: 0,
        notebook_short_id: 'nb-confetti',
        body_version: 1,
        created_at: '2026-11-26T08:00:00Z',
        updated_at: '2026-11-27T09:00:00Z',
        body_markdown: `## Summary

Play a celebratory animation after order confirmation. Dismissed to keep checkout fast and low-noise.`,
    },
}

function toSpecSummary({ body_markdown: _body, ...summary }: SpaceSpecDetailApi): SpaceSpecApi {
    return summary
}

const OPEN_SPEC_STATES = new Set<SignalSpaceSpecStateEnumApi>([
    SignalSpaceSpecStateEnumApi.Proposed,
    SignalSpaceSpecStateEnumApi.Draft,
    SignalSpaceSpecStateEnumApi.Ready,
    SignalSpaceSpecStateEnumApi.Building,
])

function createSpecsMswMocks(
    initialSpecs: readonly SpaceSpecDetailApi[] = Object.values(SPEC_DETAILS_BY_ID),
    getOverrides?: Record<string, any>
): {
    get: Record<string, any>
    patch: Record<string, any>
    post: Record<string, any>
} {
    const specsById = new Map<string, SpaceSpecDetailApi>(initialSpecs.map((spec) => [spec.id, spec]))
    let createdCounter = 0

    const listResponse = (): PaginatedSpaceSpecListApi => {
        const results = Array.from(specsById.values()).map(toSpecSummary)
        return {
            count: results.length,
            next: null,
            previous: null,
            results,
        }
    }

    const currentSpace = (): SpaceApi => ({
        ...MOCK_SPACE,
        counts: {
            ...MOCK_SPACE.counts,
            open_specs: Array.from(specsById.values()).filter((spec) => OPEN_SPEC_STATES.has(spec.state)).length,
        },
    })

    return {
        get: {
            '/api/projects/:team_id/signals/spaces/:id/': () => [200, currentSpace()],
            '/api/projects/:team_id/signals/spaces/:id/specs/': () => [200, listResponse()],
            '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': ({
                params,
            }: {
                params: Record<string, string>
            }) => {
                const detail = specsById.get(String(params.spec_id).toLowerCase())
                if (!detail) {
                    return [404, { detail: 'Spec not found.' }]
                }
                return [200, detail]
            },
            ...getOverrides,
        },
        patch: {
            '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async ({
                params,
                request,
            }: {
                params: Record<string, string>
                request: Request
            }) => {
                const specId = String(params.spec_id).toLowerCase()
                const existing = specsById.get(specId)
                if (!existing) {
                    return [404, { detail: 'Spec not found.' }]
                }
                const payload = (await request.json()) as PatchedSpaceSpecUpdateApi
                const updated: SpaceSpecDetailApi = {
                    ...existing,
                    state: payload.state ?? existing.state,
                    title: payload.title ?? existing.title,
                    body_markdown: payload.body_markdown ?? existing.body_markdown,
                    updated_at: '2026-12-05T12:00:00Z',
                }
                specsById.set(specId, updated)
                return [200, toSpecSummary(updated)]
            },
        },
        post: {
            '/api/projects/:team_id/signals/spaces/:id/specs/': async ({ request }: { request: Request }) => {
                createdCounter += 1
                const payload = (await request.json()) as SpaceSpecCreateApi
                const suffix = String(createdCounter).padStart(12, '0')
                const id = `12345678-1234-4123-8123-${suffix}`
                const created: SpaceSpecDetailApi = {
                    id,
                    title: payload.title,
                    state: SignalSpaceSpecStateEnumApi.Draft,
                    owner: OWNER_ALEX,
                    proposed_by: { kind: SpaceSpecProposerKindEnumApi.Person, name: 'Alex Rivera' },
                    evidence: [],
                    evidence_count: 0,
                    notebook_short_id: `nb-created-${createdCounter}`,
                    body_version: 1,
                    created_at: '2026-12-05T12:00:00Z',
                    updated_at: '2026-12-05T12:00:00Z',
                    body_markdown: payload.body_markdown ?? '',
                }
                specsById.set(id, created)
                return [201, toSpecSummary(created)]
            },
        },
    }
}

const ALL_SPEC_DETAILS: readonly SpaceSpecDetailApi[] = Object.values(SPEC_DETAILS_BY_ID)

function SpecsMswProvider({
    initialSpecs,
    getOverrides,
    children,
}: {
    initialSpecs: readonly SpaceSpecDetailApi[]
    getOverrides?: Record<string, any>
    children: JSX.Element
}): JSX.Element {
    const mocks = useMemo(() => createSpecsMswMocks(initialSpecs, getOverrides), [initialSpecs, getOverrides])
    useStorybookMocks(mocks)
    return children
}

function specsMswDecorator(
    initialSpecs: readonly SpaceSpecDetailApi[] = ALL_SPEC_DETAILS,
    getOverrides?: Record<string, any>
): Decorator {
    return function SpecsStoryMocks(Story, context): JSX.Element {
        return (
            <SpecsMswProvider key={context.id} initialSpecs={initialSpecs} getOverrides={getOverrides}>
                <Story />
            </SpecsMswProvider>
        )
    }
}

const meta: Meta<typeof SpaceSpecsTab> = {
    title: 'Scenes-App/Signals/Spaces/Space specs',
    component: SpaceSpecsTab,
    args: {
        spaceId: SPACE_ID,
    },
    decorators: [
        (Story) => (
            <TooltipProvider>
                <div className="mx-auto w-full max-w-4xl" data-quill>
                    <Story />
                </div>
            </TooltipProvider>
        ),
        specsMswDecorator(),
    ],
    parameters: {
        layout: 'padded',
        mockDate: '2026-12-05 12:00:00',
        pageUrl: inboxSpaceUrl(SPACE_ID, 'specs'),
        featureFlags: {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
            [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
        },
        testOptions: {
            snapshotBrowsers: [],
            waitForSelector: '[data-attr="inbox-space-specs-tab"]',
        },
    },
}
export default meta

type Story = StoryObj<typeof SpaceSpecsTab>

export const Populated: Story = {
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-specs-group-proposed"]',
        },
    },
}

export const PopulatedPhoneWidth: Story = {
    render: (args) => (
        <div className="w-full max-w-[390px] border border-border bg-background p-4">
            <SpaceSpecsTab {...args} />
        </div>
    ),
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-specs-group-proposed"]',
        },
    },
}

export const WithDrawerOpen: Story = {
    parameters: {
        pageUrl: inboxSpaceSpecUrl(SPACE_ID, SPEC_PROPOSED_ID),
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-spec-body"]',
        },
    },
}

export const WithDrawerPhoneWidth: Story = {
    globals: {
        viewport: { value: 'phone', isRotated: false },
    },
    parameters: {
        pageUrl: inboxSpaceSpecUrl(SPACE_ID, SPEC_PROPOSED_ID),
        viewport: {
            options: {
                phone: {
                    name: 'Phone',
                    styles: { width: '390px', height: '844px' },
                    type: 'mobile',
                },
            },
        },
        testOptions: {
            viewport: { width: 390, height: 844 },
            waitForSelector: '[data-attr="inbox-space-spec-body"]',
        },
    },
}

export const WithDrawerRestricted: Story = {
    decorators: [
        specsMswDecorator(ALL_SPEC_DETAILS, {
            '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => [
                403,
                { detail: 'You do not have access to this notebook.' },
            ],
        }),
    ],
    parameters: {
        pageUrl: inboxSpaceSpecUrl(SPACE_ID, SPEC_DRAFT_ID),
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-spec-drawer-forbidden"]',
        },
    },
}

export const Loading: Story = {
    decorators: [
        specsMswDecorator([], {
            '/api/projects/:team_id/signals/spaces/:id/specs/': () => new Promise(() => {}),
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-specs-loading"]',
        },
    },
}

export const Empty: Story = {
    decorators: [specsMswDecorator([])],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-specs-empty"]',
        },
    },
}

export const ErrorState: Story = {
    decorators: [
        specsMswDecorator([], {
            '/api/projects/:team_id/signals/spaces/:id/specs/': () => [500, { detail: 'Internal server error.' }],
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-specs-error"]',
        },
    },
}
