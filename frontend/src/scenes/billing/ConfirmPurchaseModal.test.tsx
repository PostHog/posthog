/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { dayjs } from 'lib/dayjs'
import { billingLogic } from 'lib/logic/billing/billingLogic'

import { defaultPlatformAddons } from '~/mocks/fixtures/_billing_platform_addons'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { BillingPlan, BillingProductV2AddonType } from '~/types'

import type { BillingCreditBalanceApi } from 'products/billing/frontend/generated/api.schemas'

import { billingProductLogic } from './billingProductLogic'
import { ConfirmPurchaseModal } from './ConfirmPurchaseModal'

const scale = defaultPlatformAddons.find((addon) => addon.type === BillingPlan.Scale) as BillingProductV2AddonType

describe('ConfirmPurchaseModal', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it.each([
        {
            mode: 'Stripe balance',
            balance: { mode: 'legacy', available: '100', expires_at: null } satisfies BillingCreditBalanceApi,
            total: 'Amount due today',
            appliedBalance: true,
            copy: /will be charged now/,
        },
        {
            mode: 'ledger credit',
            balance: { mode: 'ledger', available: '1000', pending: '0', pools: [] } satisfies BillingCreditBalanceApi,
            total: 'Total before credits',
            appliedBalance: false,
            copy: /Any credits you can use for Scale are applied on that invoice/,
        },
    ])('itemizes the charge for $mode', async ({ balance, total, appliedBalance, copy }) => {
        useMocks({
            get: {
                '/api/organizations/:organization_id/billing/': () => [
                    200,
                    {
                        customer_id: 'cus_test',
                        subscription_level: 'paid',
                        products: [],
                        discount_amount_usd: '100',
                        billing_period: {
                            current_period_start: dayjs().subtract(12, 'hour'),
                            current_period_end: dayjs().add(12, 'hour'),
                            interval: 'month',
                        },
                    },
                ],
                '/api/organizations/:organization_id/billing/credits/balance/': balance,
            },
        })
        billingLogic.mount()
        await expectLogic(billingLogic, () => billingLogic.actions.loadBilling()).toFinishAllListeners()
        await expectLogic(billingLogic, () => billingLogic.actions.loadCreditBalance()).toFinishAllListeners()
        billingProductLogic({ product: scale }).mount()
        billingProductLogic({ product: scale }).actions.showConfirmPurchaseModal()

        render(
            <Provider>
                <ConfirmPurchaseModal product={scale} />
            </Provider>
        )

        expect(screen.getByText(total)).toBeInTheDocument()
        expect(screen.queryByText('Applied balance') !== null).toBe(appliedBalance)
        expect(screen.getByText(copy)).toBeInTheDocument()
    })
})
