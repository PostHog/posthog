import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type {
    EmailSendingAllowanceApi,
    IspSendingHealthApi,
    WorkflowEmailSendingRatesApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { messagingChannelsLogic } from '../../MessagingOverview/messagingChannelsLogic'
import { ReputationActionInbox } from '../../MessagingOverview/sections/health/ReputationActionInbox'
import {
    ReputationContextInput,
    ReputationStatus,
    buildReputationContext,
    reputationActions,
    reputationStatus,
} from './reputationActions'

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
        isp: 'gmail',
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

function actionsFor(input: ReputationContextInput): { ids: string[]; status: ReputationStatus } {
    const context = buildReputationContext(input)
    const actions = reputationActions(context)
    return { ids: actions.map((action) => action.id), status: reputationStatus(context, actions) }
}

describe('reputationActions', () => {
    it.each<[string, ReputationContextInput, { ids: string[]; status: ReputationStatus }]>([
        ['a project that has sent nothing', {}, { ids: [], status: 'no_email' }],
        [
            'a project with healthy rates',
            { reputation: { bounce_rate: 0.01, complaint_rate: 0, emails_sent: 5000 } },
            { ids: [], status: 'healthy' },
        ],
        [
            'a suspended project',
            { sendingSuspended: true, reputation: { bounce_rate: 0, complaint_rate: 0, emails_sent: 10 } },
            { ids: ['sending-paused'], status: 'paused' },
        ],
        [
            'a high bounce rate',
            { reputation: { bounce_rate: 0.08, complaint_rate: 0, emails_sent: 5000 } },
            { ids: ['project-bounce-rate'], status: 'at_risk' },
        ],
        [
            'an elevated complaint rate',
            { reputation: { bounce_rate: 0, complaint_rate: 0.002, emails_sent: 5000 } },
            { ids: ['project-complaint-rate'], status: 'watch' },
        ],
        [
            'a high rate on too little volume to judge',
            { reputation: { bounce_rate: 0.5, complaint_rate: 0, emails_sent: 4 } },
            { ids: [], status: 'healthy' },
        ],
        [
            'a workflow paused for its rates',
            { workflows: [workflow({ email_sending_paused: true, bounce_rate: 0.2 })] },
            { ids: ['workflow-paused-wf-1'], status: 'at_risk' },
        ],
        [
            'a workflow with a high rate that still sends',
            { workflows: [workflow({ complaint_rate: 0.01 })] },
            { ids: ['workflow-rate-wf-1'], status: 'watch' },
        ],
        [
            'only domains whose check failed, not those still unchecked',
            {
                domainStatuses: {
                    'b.example.com': { verified: false },
                    'a.example.com': null,
                    'c.example.com': { verified: true },
                },
            },
            { ids: ['domain-b.example.com'], status: 'watch' },
        ],
        [
            'a provider turning mail away, with enough volume to judge',
            { isps: [isp({ delivery_rate: 0.7 }), isp({ isp: 'yahoo', delivery_rate: 0.5, emails_sent: 20 })] },
            { ids: ['isp-gmail'], status: 'healthy' },
        ],
    ])('reports %s', (_, input, expected) => {
        expect(actionsFor(input)).toEqual(expected)
    })

    it.each<[string, Partial<EmailSendingAllowanceApi>, boolean, { severity: string; cta: string | null } | null]>([
        ['under the warning share', { emails_sent_last_day: 700 }, true, null],
        ['near the allowance', { emails_sent_last_day: 850 }, true, { severity: 'warning', cta: 'tier_increase' }],
        ['over the allowance', { emails_sent_last_day: 1200 }, true, { severity: 'critical', cta: 'tier_increase' }],
        [
            'near it without a plan that can ask for more',
            { emails_sent_last_day: 850 },
            false,
            { severity: 'warning', cta: null },
        ],
        ['near it on the top tier', { emails_sent_last_day: 850, tier: 4 }, true, { severity: 'warning', cta: null }],
        ['near it while the allowance is not enforced', { emails_sent_last_day: 1200, enforced: false }, true, null],
    ])('flags the allowance %s', (_, overrides, canRequestTierIncrease, expected) => {
        const actions = reputationActions(
            buildReputationContext({ allowance: { ...ALLOWANCE, ...overrides }, canRequestTierIncrease })
        )
        const allowance = actions.find((action) => action.id === 'allowance')

        expect(allowance ? { severity: allowance.severity, cta: allowance.cta?.kind ?? null } : null).toEqual(expected)
    })

    it.each<[string, string, string | null]>([
        ['DKIM', 'LOW', 'channels'],
        ['BOUNCE', 'HIGH', 'suppression'],
        ['COMPLAINT', 'HIGH', 'topics'],
        ['IP_LISTING', 'LOW', null],
    ])('sends a %s finding to the place that fixes it', (findingType, impact, cta) => {
        const [action] = reputationActions(
            buildReputationContext({
                aws: {
                    health: 'warning',
                    sending_status: 'ENABLED',
                    findings: [{ finding_type: findingType, impact, description: '', last_updated_at: null }],
                } as ReputationContextInput['aws'],
            })
        )

        expect([action.severity, action.cta?.kind ?? null]).toEqual([impact === 'HIGH' ? 'critical' : 'warning', cta])
    })

    it('puts critical actions first and keeps rule order within a severity', () => {
        const { ids } = actionsFor({
            reputation: { bounce_rate: 0.04, complaint_rate: 0.01, emails_sent: 5000 },
            workflows: [workflow({ hog_flow_id: 'wf-2', email_sending_paused: true })],
            domainStatuses: { 'mail.example.com': { verified: false } },
            isps: [isp({ delivery_rate: 0.5 })],
        })

        expect(ids).toEqual([
            'workflow-paused-wf-2',
            'project-complaint-rate',
            'project-bounce-rate',
            'domain-mail.example.com',
            'isp-gmail',
        ])
    })

    it('keeps the rows that name a workflow or a domain out of recordings', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/reputation': () => [
                    200,
                    {
                        aws: null,
                        reputation: { bounce_rate: 0.08, complaint_rate: 0, emails_sent: 5000 },
                        workflows: [workflow({ hog_flow_name: 'Acme renewal', email_sending_paused: true })],
                        isps: [],
                        isp_shared_domains: [],
                        isp_withheld_domains: [],
                        email_sending_suspended: false,
                        email_sending_suspended_at: null,
                        email_sending_suspension_reason: '',
                        sending_allowance: null,
                    },
                ],
                '/api/projects/:team_id/integrations/': () => [
                    200,
                    {
                        count: 1,
                        next: null,
                        previous: null,
                        results: [
                            {
                                id: 1,
                                kind: 'email',
                                config: {
                                    domain: 'mail.example.com',
                                    email: 'hello@mail.example.com',
                                    name: 'Example',
                                },
                                display_name: 'hello@mail.example.com',
                                errors: '',
                                created_at: '2026-11-02T09:00:00Z',
                                created_by: null,
                            },
                        ],
                    },
                ],
                '/api/projects/:team_id/integrations/:id/email/status/': () => [
                    200,
                    { status: 'pending', verified: false, checked_at: null, steps: [], records: [] },
                ],
                '/api/projects/:team_id/hog_flows/messaging_overview/': () => [500, { detail: 'Server error' }],
            },
        })
        initKeaTests()
        const channels = messagingChannelsLogic()
        channels.mount()
        await expectLogic(channels).toDispatchActions(['loadIntegrationsSuccess'])
        channels.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        render(
            <Provider>
                <ReputationActionInbox />
            </Provider>
        )

        await waitFor(() =>
            expect(document.querySelectorAll('[data-attr="messaging-hub-reputation-action"]')).toHaveLength(3)
        )
        const hidden = (text: string | RegExp): boolean => !!screen.getByText(text).closest('.ph-no-capture')

        expect([
            hidden('Acme renewal stopped sending email'),
            hidden("mail.example.com isn't verified"),
            hidden(/^Bounce rate at/),
        ]).toEqual([true, true, false])
        cleanup()
        channels.unmount()
    })
})
