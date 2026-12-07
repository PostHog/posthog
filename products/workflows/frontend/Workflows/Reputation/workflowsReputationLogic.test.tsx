import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { supportLogic } from 'lib/components/Support/supportLogic'
import { billingLogic } from 'lib/logic/billing/billingLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { BillingType } from '~/types'

import type { EmailSendingAllowanceApi } from 'products/workflows/frontend/generated/api.schemas'

import { WorkflowsReputation } from './WorkflowsReputation'
import { workflowsReputationLogic } from './workflowsReputationLogic'

jest.mock('posthog-js')

const allowance: EmailSendingAllowanceApi = {
    tier: 2,
    max_tier: 4,
    emails_per_day: 50000,
    max_batch_audience: 25000,
    rate_limited_max_batch_audience: null,
    emails_sent_last_day: 18400,
    enforced: true,
    next_tier: null,
    recent_rates: null,
    recent_changes: [],
}

describe('workflowsReputationLogic', () => {
    let integrationRequests: number

    beforeEach(() => {
        integrationRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/reputation': { workflows: [], isps: [] },
                '/api/projects/:team_id/integrations/': () => {
                    integrationRequests += 1
                    return [200, { count: 0, next: null, previous: null, results: [] }]
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('shows sending health without asking for the email integrations while the messaging hub is off', async () => {
        render(
            <Provider>
                <WorkflowsReputation />
            </Provider>
        )

        expect(await screen.findByText('No workflows have sent email in the last 30 days.')).toBeInTheDocument()
        await expectLogic(workflowsReputationLogic).toFinishAllListeners()
        expect(integrationRequests).toBe(0)
    })

    it('shows the request on a paid plan', async () => {
        const logic = workflowsReputationLogic()
        logic.mount()
        billingLogic.actions.loadBillingSuccess({ subscription_level: 'paid' } as BillingType)

        expect(logic.values.canRequestSendingTierIncrease).toBe(true)
    })

    it('opens the support composer with the tier request details attached', async () => {
        const logic = workflowsReputationLogic()
        logic.mount()

        await expectLogic(logic, () => logic.actions.requestSendingTierIncrease(allowance)).toFinishAllListeners()

        expect(supportLogic.values.isEmailFormOpen).toBe(true)
        expect(supportLogic.values.sendSupportRequest).toMatchObject({ kind: 'support' })
        const context = supportLogic.values.sendSupportRequest.ticket_context ?? ''
        expect(context.split('\n')[0]).toBe('Email sending tier increase request')
        expect(context).toContain('Current tier: 2 of 4')
    })
})
