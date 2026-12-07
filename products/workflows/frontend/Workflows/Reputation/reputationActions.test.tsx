import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { Provider } from 'kea'

import { supportLogic } from 'lib/components/Support/supportLogic'
import { billingLogic } from 'lib/logic/billing/billingLogic'

import { billingJson } from '~/mocks/fixtures/_billing'
import { useMocks } from '~/mocks/jest'
import type { Mocks } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'

import type {
    EmailSendingAllowanceApi,
    IspSendingHealthApi,
    TeamEmailReputationResponseApi,
    WorkflowEmailSendingRatesApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { messagingOverviewLogic } from '../../MessagingOverview/messagingOverviewLogic'
import { ReputationActionInbox } from '../../MessagingOverview/sections/health/ReputationActionInbox'
import { ReputationStatusStrip } from '../../MessagingOverview/sections/health/ReputationStatusStrip'
import { useDomainChecks } from '../../MessagingOverview/useDomainChecks'

jest.mock('posthog-js')

const ALLOWANCE: EmailSendingAllowanceApi = {
    tier: 2,
    max_tier: 4,
    emails_per_day: 1000,
    max_batch_audience: 500,
    rate_limited_max_batch_audience: null,
    emails_sent_last_day: 100,
    enforced: true,
    next_tier: null,
    recent_rates: null,
    recent_changes: [],
}

function workflow(overrides: Partial<WorkflowEmailSendingRatesApi>): WorkflowEmailSendingRatesApi {
    return {
        bounce_rate: 0,
        complaint_rate: 0,
        emails_sent: 1000,
        hog_flow_id: 'wf-1',
        hog_flow_name: 'Welcome',
        email_sending_paused: false,
        email_sending_paused_at: null,
        email_sending_paused_reason: '',
        ...overrides,
    }
}

function isp(overrides: Partial<IspSendingHealthApi>): IspSendingHealthApi {
    return {
        isp: 'Gmail',
        emails_sent: 500,
        delivery_rate: 0.99,
        bounce_rate: 0,
        transient_bounce_rate: 0,
        complaint_rate: 0,
        complaint_base: 0,
        unavailable: [],
        ...overrides,
    } as IspSendingHealthApi
}

type HealthResponse = Partial<Omit<TeamEmailReputationResponseApi, 'reputation'>> & {
    reputation?: Partial<TeamEmailReputationResponseApi['reputation']> | null
}

interface HealthInput {
    response?: HealthResponse
    /** Whether the organization's plan lets it ask support for a higher sending allowance. */
    paidPlan?: boolean
    /** Each sender domain, with whether its DNS check says it is verified, or null when the check fails. */
    domains?: Record<string, boolean | null>
}

interface ShownHealth {
    status: string | null
    actions: string[]
}

function DomainChecks(): null {
    useDomainChecks()
    return null
}

function healthMocks({ response = {}, domains = {}, paidPlan = true }: HealthInput): Mocks {
    const senders = Object.entries(domains)
    return {
        get: {
            '/api/projects/:team_id/hog_flows/reputation/': () => [
                200,
                {
                    aws: null,
                    reputation: null,
                    workflows: [],
                    isps: [],
                    isp_shared_domains: [],
                    isp_withheld_domains: [],
                    email_sending_suspended: false,
                    email_sending_suspended_at: null,
                    email_sending_suspension_reason: '',
                    sending_allowance: null,
                    ...response,
                },
            ],
            '/api/projects/:team_id/integrations/': () => [
                200,
                {
                    count: senders.length,
                    next: null,
                    previous: null,
                    results: senders.map(([domain], index) => ({
                        id: index + 1,
                        kind: 'email',
                        config: { domain, email: `hello@${domain}`, name: 'Example' },
                        display_name: `hello@${domain}`,
                        errors: '',
                        created_at: '2026-11-02T09:00:00Z',
                        created_by: null,
                    })),
                },
            ],
            '/api/projects/:team_id/integrations/:id/email/status/': ({ params }) => {
                const verified = senders[Number(params.id) - 1][1]
                return verified === null
                    ? [500, { detail: 'Server error' }]
                    : [
                          200,
                          {
                              status: verified ? 'verified' : 'pending',
                              verified,
                              checked_at: null,
                              steps: [],
                              records: [],
                          },
                      ]
            },
            '/api/projects/:team_id/hog_flows/messaging_overview/': () => [500, { detail: 'Server error' }],
            '/api/organizations/:organization_id/billing/': () => [
                200,
                { ...billingJson, subscription_level: paidPlan ? 'paid' : 'free', trial: null },
            ],
        },
    }
}

function renderHealth(): void {
    initKeaTests()
    render(
        <Provider>
            <DomainChecks />
            <ReputationStatusStrip />
            <ReputationActionInbox />
        </Provider>
    )
    billingLogic.actions.loadBilling()
}

/** The title and urgency of the action row with this title, as shown, or null when there is none. */
function shownAction(title: string): string[] | null {
    const row = screen.queryByTitle(title)?.closest<HTMLElement>('[data-attr="messaging-hub-reputation-action"]')
    return row ? [title, within(row).getByText(/^Fix (now|soon)$/).textContent ?? ''] : null
}

function ctaButton(kind: string): HTMLElement | null {
    return document.querySelector<HTMLElement>(`[data-attr="messaging-hub-reputation-cta-${kind}"]`)
}

function shownHealth(): ShownHealth {
    const strip = document.querySelector('[data-attr="messaging-hub-reputation-status"]')
    return {
        status: strip
            ? (within(strip as HTMLElement).getByText('Sending health').nextSibling?.textContent ?? null)
            : null,
        actions: Array.from(
            document.querySelectorAll('[data-attr="messaging-hub-reputation-action"] span[title]'),
            (title) => title.textContent ?? ''
        ),
    }
}

describe('reputationActions', () => {
    afterEach(() => {
        cleanup()
    })

    it.each<[string, HealthInput, ShownHealth]>([
        ['a project that has sent nothing', {}, { status: 'No email yet', actions: [] }],
        [
            'a project with healthy rates',
            { response: { reputation: { bounce_rate: 0.01, complaint_rate: 0, emails_sent: 5000 } } },
            { status: 'Healthy', actions: [] },
        ],
        [
            'a suspended project',
            {
                response: {
                    email_sending_suspended: true,
                    reputation: { bounce_rate: 0, complaint_rate: 0, emails_sent: 10 },
                },
            },
            { status: 'Paused', actions: ['Email sending is paused'] },
        ],
        [
            'a high bounce rate',
            { response: { reputation: { bounce_rate: 0.08, complaint_rate: 0, emails_sent: 5000 } } },
            { status: 'At risk', actions: ['Bounce rate at 8.00%'] },
        ],
        [
            'an elevated complaint rate',
            { response: { reputation: { bounce_rate: 0, complaint_rate: 0.002, emails_sent: 5000 } } },
            { status: 'Watch', actions: ['Spam complaints at 0.20%'] },
        ],
        [
            'a high rate on too little volume to judge',
            { response: { reputation: { bounce_rate: 0.5, complaint_rate: 0, emails_sent: 4 } } },
            { status: 'Healthy', actions: [] },
        ],
        [
            'a workflow paused for its rates',
            { response: { workflows: [workflow({ email_sending_paused: true, bounce_rate: 0.2 })] } },
            { status: 'At risk', actions: ['Welcome stopped sending email'] },
        ],
        [
            'a workflow with a high rate that still sends',
            { response: { workflows: [workflow({ complaint_rate: 0.01 })] } },
            { status: 'Watch', actions: ['Welcome has 1.00% spam complaints'] },
        ],
        [
            'only domains whose check says unverified, not those whose check failed',
            { domains: { 'b.example.com': false, 'a.example.com': null, 'c.example.com': true } },
            { status: 'Watch', actions: ["b.example.com isn't verified"] },
        ],
        [
            'a provider turning mail away, with enough volume to judge',
            {
                response: {
                    isps: [isp({ delivery_rate: 0.7 }), isp({ isp: 'Yahoo', delivery_rate: 0.5, emails_sent: 20 })],
                },
            },
            { status: 'Healthy', actions: ['Gmail accepts 70.00% of your email'] },
        ],
        [
            'critical actions first, in rule order within a severity',
            {
                response: {
                    reputation: { bounce_rate: 0.04, complaint_rate: 0.01, emails_sent: 5000 },
                    workflows: [workflow({ hog_flow_name: 'Renewal', email_sending_paused: true })],
                    isps: [isp({ delivery_rate: 0.5 })],
                },
                domains: { 'mail.example.com': false },
            },
            {
                status: 'At risk',
                actions: [
                    'Renewal stopped sending email',
                    'Spam complaints at 1.00%',
                    'Bounce rate at 4.00%',
                    "mail.example.com isn't verified",
                    'Gmail accepts 50.00% of your email',
                ],
            },
        ],
    ])('shows %s', async (_, input, expected) => {
        useMocks(healthMocks(input))
        renderHealth()

        await waitFor(() => expect(shownHealth()).toEqual(expected))
    })

    it.each<[string, Partial<EmailSendingAllowanceApi>, boolean, string[] | null, boolean]>([
        ['under the warning share', { emails_sent_last_day: 700 }, true, null, false],
        [
            'near the allowance',
            { emails_sent_last_day: 850 },
            true,
            ["Near today's sending allowance", 'Fix soon'],
            true,
        ],
        [
            'over the allowance',
            { emails_sent_last_day: 1200 },
            true,
            ["Over today's sending allowance", 'Fix now'],
            true,
        ],
        [
            'near it on a plan that cannot ask for more',
            { emails_sent_last_day: 850 },
            false,
            ["Near today's sending allowance", 'Fix soon'],
            false,
        ],
        [
            'near it on the top tier',
            { emails_sent_last_day: 850, tier: 4 },
            true,
            ["Near today's sending allowance", 'Fix soon'],
            false,
        ],
        [
            'near it while the allowance is not enforced',
            { emails_sent_last_day: 1200, enforced: false },
            true,
            null,
            false,
        ],
    ])('flags the allowance %s', async (_, overrides, paidPlan, row, offersIncrease) => {
        useMocks(healthMocks({ response: { sending_allowance: { ...ALLOWANCE, ...overrides } }, paidPlan }))
        renderHealth()
        await waitFor(() => expect(billingLogic.values.billing?.subscription_level).toEqual(paidPlan ? 'paid' : 'free'))
        await waitFor(() => expect(shownHealth().status).not.toBeNull())

        expect([
            shownAction("Over today's sending allowance") ?? shownAction("Near today's sending allowance"),
            ctaButton('tier_increase')?.textContent ?? null,
        ]).toEqual([row, offersIncrease ? 'Request a higher allowance' : null])
    })

    it('opens a support request for a higher allowance from the allowance row', async () => {
        useMocks(healthMocks({ response: { sending_allowance: { ...ALLOWANCE, emails_sent_last_day: 1200 } } }))
        renderHealth()
        const button = await waitFor(() => {
            expect(ctaButton('tier_increase')).not.toBeNull()
            return ctaButton('tier_increase') as HTMLElement
        })

        fireEvent.click(button)

        expect([supportLogic.values.isSupportFormOpen, supportLogic.values.sendSupportRequest.kind]).toEqual([
            true,
            'support',
        ])
    })

    it.each<[string, string, string[], [string, string, string | null] | null]>([
        ['DKIM', 'LOW', ['DKIM setup', 'Fix soon'], ['Check DNS records', 'channels', null]],
        ['BOUNCE', 'HIGH', ['Bounces', 'Fix now'], ['View suppression list', 'audience', 'suppression']],
        ['COMPLAINT', 'HIGH', ['Spam complaints', 'Fix now'], ['Review topics', 'audience', 'topics']],
        ['IP_LISTING', 'LOW', ['Blocklist listing', 'Fix soon'], null],
    ])('sends a %s finding to the place that fixes it', async (findingType, impact, row, destination) => {
        useMocks(
            healthMocks({
                response: {
                    aws: {
                        health: 'warning',
                        sending_status: 'ENABLED',
                        findings: [{ finding_type: findingType, impact, description: '', last_updated_at: null }],
                    } as TeamEmailReputationResponseApi['aws'],
                },
            })
        )
        renderHealth()
        await waitFor(() => expect(shownAction(row[0])).not.toBeNull())
        const actionRow = screen
            .getByTitle(row[0])
            .closest<HTMLElement>('[data-attr="messaging-hub-reputation-action"]') as HTMLElement
        const button = actionRow.querySelector<HTMLElement>('[data-attr^="messaging-hub-reputation-cta-"]')
        const label = button?.textContent ?? null
        if (button) {
            fireEvent.click(button)
        }

        const { section, sub } = messagingOverviewLogic.values.hub
        expect([shownAction(row[0]), destination && [label, section, sub]]).toEqual([row, destination])
    })

    it('keeps the rows that name a workflow or a domain out of recordings', async () => {
        useMocks(
            healthMocks({
                response: {
                    reputation: { bounce_rate: 0.08, complaint_rate: 0, emails_sent: 5000 },
                    workflows: [workflow({ hog_flow_name: 'Acme renewal', email_sending_paused: true })],
                },
                domains: { 'mail.example.com': false },
            })
        )
        renderHealth()

        await waitFor(() => expect(shownHealth().actions).toHaveLength(3))
        const hidden = (text: string | RegExp): boolean => !!screen.getByText(text).closest('.ph-no-capture')

        expect([
            hidden('Acme renewal stopped sending email'),
            hidden("mail.example.com isn't verified"),
            hidden(/^Bounce rate at/),
        ]).toEqual([true, true, false])
    })
})
