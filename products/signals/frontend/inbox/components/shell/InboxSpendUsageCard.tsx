import { useActions, useValues } from 'kea'

import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { BillingProductV2Type } from '~/types'

import { inboxUsageLogic } from '../../logics/inboxUsageLogic'
import { formatCredits } from '../../utils/credits'
import { MonthlyLimitRow } from './MonthlyLimitRow'

/** The usage card once usage-based pricing has replaced per-PR pricing: AI credits used and the dollar limit. */
export function InboxSpendUsageCard({ spendProduct }: { spendProduct: BillingProductV2Type }): JSX.Element {
    const { spendCredits, quotaLimited, canAccessBilling, customLimitUsd } = useValues(inboxUsageLogic)
    const { openModal } = useActions(inboxUsageLogic)

    return (
        <div className="flex flex-col items-start gap-2">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                <span className="text-[13px] font-semibold">AI credits used</span>
                {quotaLimited && <LemonTag type="warning">Spending limit reached</LemonTag>}
            </div>
            {spendCredits != null && (
                <span className="text-xs tabular-nums" translate="no">
                    {formatCredits(spendCredits)}
                </span>
            )}
            {quotaLimited && (
                <span className="text-xs text-secondary">
                    New work is paused. Work already underway will finish.
                    {!canAccessBilling && ' Ask an organization admin to change the limit.'}
                </span>
            )}
            {spendProduct.subscribed && (
                <MonthlyLimitRow limitUsd={customLimitUsd} editable={canAccessBilling && !quotaLimited} />
            )}
            {canAccessBilling && (
                <div className="flex flex-wrap gap-2">
                    {spendProduct.subscribed && quotaLimited && (
                        <LemonButton
                            type="primary"
                            size="small"
                            onClick={openModal}
                            data-attr="inbox-usage-increase-limit"
                        >
                            Increase limit
                        </LemonButton>
                    )}
                    <LemonButton size="small" type="secondary" to={urls.organizationBilling()}>
                        View usage and limits
                    </LemonButton>
                </div>
            )}
        </div>
    )
}
