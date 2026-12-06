import type { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/dom'
import { useEffect } from 'react'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import {
    type PaginatedSignalReportListListApi,
    type PaginatedSpaceListApi,
    RankingStatusEnumApi,
    type SignalReportListApi,
    SignalReportStatusEnumApi,
    SignalReportWorkStateEnumApi,
    type SpaceApi,
    SpaceSetupStatusEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { userEvent } from 'storybook/test'

import { type SignalReport } from '../../inbox/types'
import { ReportSpacesDialog } from './ReportSpacesDialog'
import { openReportSpacesDialog } from './reportSpacesDialogLogic'
import { SpaceReportsTab } from './SpaceReportsTab'

const SPACE_CHECKOUT_ID = '11111111-1111-4111-8111-111111111111'
const SPACE_BILLING_ID = '22222222-2222-4222-8222-222222222222'
const SPACE_MOBILE_ID = '33333333-3333-4333-8333-333333333333'

const MOCK_SPACES: SpaceApi[] = [
    {
        id: SPACE_CHECKOUT_ID,
        name: 'Checkout',
        description: 'Cart, payment form, and receipt emails.',
        collection_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-checkout',
        goals: [],
        counts: { open_reports: 3, scouts: 2, open_specs: 1 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
    },
    {
        id: SPACE_BILLING_ID,
        name: 'Billing',
        description: 'Invoices, upgrades, and seat limits.',
        collection_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
        collection_path: 'Billing',
        context_notebook_short_id: 'nb-billing',
        goals: [],
        counts: { open_reports: 1, scouts: 1, open_specs: 0 },
        created_by: null,
        created_at: '2026-12-02T09:00:00Z',
        updated_at: '2026-12-04T16:00:00Z',
    },
    {
        id: SPACE_MOBILE_ID,
        name: 'Mobile app',
        description: 'iOS and Android onboarding and push notifications.',
        collection_id: 'cccccccc-cccc-4ccc-8ccc-cccccccccccc',
        collection_path: 'Mobile app',
        context_notebook_short_id: 'nb-mobile',
        goals: [],
        counts: { open_reports: 0, scouts: 1, open_specs: 2 },
        created_by: null,
        created_at: '2026-12-03T11:00:00Z',
        updated_at: '2026-12-05T08:00:00Z',
    },
]

function makeMockReportRow(overrides: Partial<SignalReportListApi> = {}): SignalReportListApi {
    return {
        id: '10000000-0000-4000-8000-000000000001',
        title: 'Payment retry hangs on Safari after 3DS challenge',
        summary: 'Shoppers retrying a declined card stay on a disabled button.',
        summary_lead: 'Shoppers retrying a declined card stay on a disabled button.',
        reviewer_assignment: null,
        status: SignalReportStatusEnumApi.Ready,
        monitoring_started_at: null,
        monitoring_ended_at: null,
        total_weight: 24,
        signal_count: 8,
        signals_at_run: 8,
        collapsed_note_count: 0,
        startup_failure: null,
        created_at: '2026-12-02T09:30:00Z',
        updated_at: '2026-12-05T10:15:00Z',
        artefact_count: 2,
        charts: [],
        metrics: [],
        suggested_prompts: [],
        tags: ['checkout', 'safari'],
        source_suggestion: null,
        priority: 'P0',
        actionability: 'immediately_actionable',
        already_addressed: false,
        decisions: null,
        dismissal_reason: null,
        dismissal_note: null,
        suppression_source: null,
        suppression_explanation: null,
        repo_slug: null,
        is_self_improvement_report: false,
        research_context: null,
        is_suggested_reviewer: true,
        suggested_reviewer_count: 2,
        source_products: ['error_tracking'],
        scout_name: 'signals-scout-checkout',
        implementation_pr_url: null,
        pull_requests: [],
        implementation_pr_state: null,
        implementation_pr_merged: false,
        tracker_issue_url: null,
        tracker_issue_reference: null,
        tracker_issue_error: null,
        source_issues: [],
        work_state: SignalReportWorkStateEnumApi.Unclaimed,
        assignee: null,
        implementation_in_flight: false,
        refund: null,
        refund_ineligibility_reason: null,
        billing_exempt_reason: null,
        channel_id: null,
        space_ids: [SPACE_CHECKOUT_ID],
        ranking: {
            status: RankingStatusEnumApi.Unscored,
            model: null,
            scored_at: null,
            predictions: [],
        },
        plan: null,
        monitoring_summary: null,
        monitoring_outcome: null,
        link_summary: null,
        inbox_merge_key: null,
        personal_tier: null,
        personal_reason: null,
        ...overrides,
    }
}

const MOCK_REPORT_ROWS: SignalReportListApi[] = [
    makeMockReportRow(),
    makeMockReportRow({
        id: '10000000-0000-4000-8000-000000000002',
        title: 'Coupon discount clears when switching shipping country',
        summary: 'Applying a valid promo code then changing country drops the discount.',
        summary_lead: 'Applying a valid promo code then changing country drops the discount.',
        total_weight: 12,
        signal_count: 3,
        signals_at_run: 3,
        created_at: '2026-12-03T14:00:00Z',
        updated_at: '2026-12-05T08:45:00Z',
        artefact_count: 1,
        is_suggested_reviewer: false,
        suggested_reviewer_count: 1,
        priority: 'P2',
        tags: ['checkout'],
        source_products: ['session_replay'],
        scout_name: null,
        implementation_pr_url: 'https://github.com/example/app/pull/412',
        implementation_pr_state: 'open',
        space_ids: [SPACE_CHECKOUT_ID, SPACE_BILLING_ID],
    }),
]

const POPULATED_REPORTS: PaginatedSignalReportListListApi = {
    count: MOCK_REPORT_ROWS.length,
    next: null,
    previous: null,
    results: MOCK_REPORT_ROWS,
}

const EMPTY_REPORTS: PaginatedSignalReportListListApi = {
    count: 0,
    next: null,
    previous: null,
    results: [],
}

const POPULATED_SPACES: PaginatedSpaceListApi = {
    count: MOCK_SPACES.length,
    next: null,
    previous: null,
    results: MOCK_SPACES,
}

const baseMocks = {
    get: {
        '/api/projects/:team_id/signals/reports/available_reviewers': () => [200, {}],
        '/api/projects/:team_id/signals/reports/': () => [200, POPULATED_REPORTS],
        '/api/projects/:team_id/signals/spaces/': () => [200, POPULATED_SPACES],
        '/api/projects/:team_id/signals/spaces/setup/': () => [
            200,
            { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
        ],
        '/api/projects/:team_id/signals/spaces/:id/': () => [200, MOCK_SPACES[0]],
    },
    post: {
        '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
        '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, MOCK_SPACES[0]],
    },
    delete: {
        '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => [204, null],
    },
}

const meta: Meta<typeof SpaceReportsTab> = {
    title: 'Scenes-App/Signals/Spaces/Space reports tab',
    component: SpaceReportsTab,
    args: {
        spaceId: SPACE_CHECKOUT_ID,
    },
    decorators: [
        mswDecorator(baseMocks),
        (Story) => (
            <TooltipProvider>
                <div className="mx-auto max-w-4xl p-4" data-quill>
                    <Story />
                </div>
            </TooltipProvider>
        ),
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
        },
    },
}
export default meta

type Story = StoryObj<typeof SpaceReportsTab>

export const Populated: Story = {
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-reports"]',
        },
    },
}

export const Loading: Story = {
    decorators: [
        mswDecorator({
            ...baseMocks,
            get: {
                ...baseMocks.get,
                '/api/projects/:team_id/signals/reports/': () => new Promise(() => {}),
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-reports-loading"]',
            waitForLoadersToDisappear: false,
        },
    },
}

export const Empty: Story = {
    decorators: [
        mswDecorator({
            ...baseMocks,
            get: {
                ...baseMocks.get,
                '/api/projects/:team_id/signals/reports/': () => [200, EMPTY_REPORTS],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-reports-empty"]',
        },
    },
}

export const ErrorState: Story = {
    decorators: [
        mswDecorator({
            ...baseMocks,
            get: {
                ...baseMocks.get,
                '/api/projects/:team_id/signals/reports/': () => [500, { detail: 'Internal error' }],
            },
        }),
    ],
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-space-reports-error"]',
        },
    },
}

export const PhoneWidth: Story = {
    parameters: {
        testOptions: {
            viewport: { width: 360, height: 844 },
            waitForSelector: '[data-attr="inbox-report-row-more"]',
        },
    },
}

export const RowMenuOpen: Story = {
    globals: {
        viewport: { value: 'phone', isRotated: false },
    },
    play: async ({ canvasElement }) => {
        const trigger = await waitFor(() => {
            const button = canvasElement.querySelector<HTMLButtonElement>('[data-attr="inbox-report-row-more"]')
            if (!button) {
                throw new Error('Row menu trigger not rendered yet')
            }
            return button
        })
        await userEvent.click(trigger)
        await waitFor(() => {
            if (!document.body.querySelector('[data-attr="inbox-report-row-remove-from-space"]')) {
                throw new Error('Remove from this space item not rendered yet')
            }
        })
    },
    parameters: {
        viewport: {
            options: {
                phone: {
                    name: 'Phone',
                    styles: { width: '360px', height: '844px' },
                    type: 'mobile',
                },
            },
        },
        testOptions: {
            viewport: { width: 360, height: 844 },
            waitForSelector: '[data-attr="inbox-report-row-remove-from-space"]',
        },
    },
}

function AddToSpaceDialogPreview(): JSX.Element {
    useEffect(() => {
        openReportSpacesDialog(MOCK_REPORT_ROWS[1] as unknown as SignalReport, 'inbox_row')
    }, [])
    return <ReportSpacesDialog surface="inbox_row" />
}

export const AddToSpaceDialog: Story = {
    render: () => <AddToSpaceDialogPreview />,
    parameters: {
        testOptions: {
            waitForSelector: '[data-attr="inbox-report-spaces-dialog"]',
        },
    },
}

const UNBROKEN_100_CHAR_SPACE_NAME =
    'CheckoutPaymentsAuthorizationVerificationAndFraudScreeningPipelineMonitoringServiceIntegrationSpace1'

export const AddToSpaceDialogPhoneWidthLongName: Story = {
    render: () => <AddToSpaceDialogPreview />,
    decorators: [
        mswDecorator({
            ...baseMocks,
            get: {
                ...baseMocks.get,
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    {
                        count: 2,
                        next: null,
                        previous: null,
                        results: [
                            {
                                ...MOCK_SPACES[0],
                                name: UNBROKEN_100_CHAR_SPACE_NAME,
                                description: 'Very long unbroken space name should truncate cleanly inside the dialog.',
                            },
                            MOCK_SPACES[1],
                        ],
                    },
                ],
            },
        }),
    ],
    parameters: {
        testOptions: {
            viewport: { width: 360, height: 844 },
            waitForSelector: '[data-attr="inbox-report-spaces-option"]',
        },
    },
}
