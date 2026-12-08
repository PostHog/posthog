/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import '@testing-library/jest-dom'

import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { billingLogic } from 'lib/logic/billing/billingLogic'

import { billingJson } from '~/mocks/fixtures/_billing'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { BillingType } from '~/types'

import type { BillingCreditBalanceApi, LedgerCreditBalanceApi } from 'products/billing/frontend/generated/api.schemas'

import { Billing } from './Billing'

const ledgerCredits: LedgerCreditBalanceApi = {
    mode: 'ledger',
    available: '450.5',
    pending: '120',
    pools: [
        {
            id: 'pool-startup',
            category: 'startup credit',
            available: '400.5',
            pending: '0',
            expires_on: '2026-09-10',
            expiry_rule: 'startup_period',
            eligibility_label: 'Data products',
            restriction: {
                kind: 'exclude',
                products: [
                    { key: 'posthog_code', name: 'PostHog Desktop' },
                    { key: 'posthog_code_usage', name: 'PostHog Desktop (usage-based)' },
                    { key: 'posthog_ai', name: 'PostHog AI' },
                    { key: 'inbox', name: 'Inbox' },
                    { key: 'inbox_usage', name: 'Self-driving inbox (usage-based)' },
                    { key: 'replay_vision', name: 'Replay vision' },
                ],
            },
        },
        {
            id: 'pool-prepaid',
            category: 'prepaid credit',
            available: '0',
            pending: '120',
            expires_on: null,
            expiry_rule: 'utc_day',
            eligibility_label: 'All products',
            restriction: null,
        },
        {
            id: 'pool-promo',
            category: 'promotional credit',
            available: '50',
            pending: '0',
            expires_on: '2026-12-31',
            expiry_rule: 'utc_day',
            eligibility_label: 'Session replay',
            restriction: { kind: 'include', products: [{ key: 'session_replay', name: 'Session replay' }] },
        },
    ],
}

const renderBilling = async (
    overrides: Partial<BillingType>,
    balance: BillingCreditBalanceApi | (() => [number, unknown]) = {
        mode: 'legacy',
        available: '999',
        expires_at: null,
    }
): Promise<void> => {
    useMocks({
        get: {
            '/api/organizations/:organization_id/billing/credits/balance/': balance,
            '/api/organizations/:organization_id/billing/coupons/overview/': { claimed_coupons: [] },
            '/api/organizations/:organization_id/billing/': () => [
                200,
                { ...billingJson, discount_amount_usd: '999.00', ...overrides },
            ],
        },
    })
    billingLogic.mount()
    await expectLogic(billingLogic, () => billingLogic.actions.loadBilling()).toFinishAllListeners()
    render(
        <Provider>
            <Billing />
        </Provider>
    )
}

describe('BillingLedgerCredits', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('shows ledger totals after cancellation and reveals each grant only when expanded', async () => {
        await renderBilling(
            {
                has_active_subscription: false,
                billing_period: undefined,
            },
            ledgerCredits
        )

        expect(await screen.findByText('Available credits')).toBeInTheDocument()
        expect(screen.getByText('$450.50')).toBeInTheDocument()
        expect(screen.getByText('Being applied')).toBeInTheDocument()
        expect(screen.getByText('$120.00')).toBeInTheDocument()
        expect(screen.queryByText('$999')).not.toBeInTheDocument()
        expect(screen.queryByText('Startup credit')).not.toBeInTheDocument()
        expect(screen.queryByText(/Startup credits stay available/)).not.toBeInTheDocument()

        await userEvent.click(screen.getByLabelText('Show credit details'))

        const credits = screen.getByLabelText('Credits')
        const prepaid = within(credits).getByText('Prepaid credit').closest('tr')!
        expect(within(prepaid).getByText('$0.00')).toBeInTheDocument()
        expect(within(prepaid).getByText('$120.00')).toBeInTheDocument()
        expect(within(prepaid).getByText('All products')).toBeInTheDocument()
        expect(within(credits).getByText('Session replay')).toBeInTheDocument()
        expect(within(credits).getByText(/Startup credits stay available/)).toBeInTheDocument()
        expect(within(credits).getByLabelText('Hide credit details')).toHaveAttribute('aria-expanded', 'true')

        const scope = within(credits).getByLabelText(/^Data products/)
        await userEvent.click(scope)
        expect(await screen.findByText('Excluded products')).toBeInTheDocument()
        expect(screen.getByText('PostHog Desktop (usage-based)')).toBeInTheDocument()
        expect(screen.getByText('Inbox')).toBeInTheDocument()
    })

    it.each([
        {
            case: 'legacy credit mode',
            balance: { mode: 'legacy', available: '999', expires_at: null },
            legacyShown: true,
        },
        {
            case: 'a checked ledger balance of zero',
            balance: { mode: 'ledger', available: '0', pending: '0', pools: [] },
            legacyShown: false,
        },
    ] satisfies { case: string; balance: BillingCreditBalanceApi; legacyShown: boolean }[])(
        'shows the legacy balance only for $case',
        async ({ balance, legacyShown }) => {
            await renderBilling({ has_active_subscription: true }, balance)
            await expectLogic(billingLogic).toFinishAllListeners()
            await screen.findByText('Current bill total')

            expect(screen.queryByText('$999') !== null).toBe(legacyShown)
            expect(screen.queryByText('Being applied')).not.toBeInTheDocument()
        }
    )

    it('keeps billing usable after a failed balance read and retries without showing Stripe credit', async () => {
        let attempts = 0
        await renderBilling({ has_active_subscription: true }, () =>
            ++attempts === 1 ? [503, { detail: 'Credits unavailable.' }] : [200, ledgerCredits]
        )

        expect(await screen.findByText('Credits unavailable.')).toBeInTheDocument()
        expect(screen.getByText('Current bill total')).toBeInTheDocument()
        expect(screen.queryByText('$999')).not.toBeInTheDocument()
        await userEvent.click(screen.getByText('Retry'))
        expect(await screen.findByText('$450.50')).toBeInTheDocument()
        expect(screen.queryByText('Credits unavailable.')).not.toBeInTheDocument()
    })
})
