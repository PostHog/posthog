import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { billingLogic } from 'lib/logic/billing/billingLogic'

import { BillingLedgerCredits } from './BillingLedgerCredits'

export function BillingCreditBalance(): JSX.Element | null {
    const { creditBalance, creditBalanceLoading, creditBalanceError } = useValues(billingLogic)
    const { loadCreditBalance } = useActions(billingLogic)

    if (creditBalanceLoading || creditBalanceError || !creditBalance) {
        return (
            <section aria-label="Credits" className="mt-6 flex items-center gap-2 text-secondary" aria-live="polite">
                <span>{creditBalanceError ? 'Credits unavailable.' : 'Loading credits…'}</span>
                {creditBalanceError && (
                    <LemonButton size="small" onClick={loadCreditBalance}>
                        Retry
                    </LemonButton>
                )}
            </section>
        )
    }

    return creditBalance.mode === 'ledger' ? <BillingLedgerCredits credits={creditBalance} /> : null
}
