import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'

import { LemonButton, LemonInput, LemonModal, LemonSkeleton, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { BillingUpgradeCTA } from 'lib/components/BillingUpgradeCTA'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { humanFriendlyCurrency } from 'lib/utils/numbers'
import { billingProductLogic } from 'scenes/billing/billingProductLogic'
import { paymentEntryLogic } from 'scenes/billing/paymentEntryLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { BillingProductV2Type } from '~/types'

import { InboxUsageStatus, inboxUsageLogic } from '../../logics/inboxUsageLogic'
import { selfDrivingTrialLogic } from '../../logics/selfDrivingTrialLogic'
import { formatCredits, usdToCredits } from '../../utils/credits'
import { SelfDrivingTrialUsage } from './SelfDrivingTrialUsage'

// Usage-bar fill colour by status. Main-app semantic Tailwind classes (not quill `--*` tokens —
// those only resolve inside `[data-quill]` subtrees).
const FILL_CLASS: Record<InboxUsageStatus, string> = {
    normal: 'bg-brand-blue',
    warning: 'bg-warning',
    limit: 'bg-danger',
}

/** A single status-coloured fill over a neutral track. Width is runtime-derived, hence inline. */
function UsageBar({ percentage, status }: { percentage: number; status: InboxUsageStatus }): JSX.Element {
    return (
        <div className="relative h-1 w-full overflow-hidden rounded-md bg-fill-tertiary">
            <div
                className={`absolute inset-y-0 left-0 ${FILL_CLASS[status]}`}
                // eslint-disable-next-line react/forbid-dom-props
                style={{ width: `${percentage}%` }}
            />
        </div>
    )
}

function UsageCardSkeleton(): JSX.Element {
    return (
        <div className="flex flex-col gap-2">
            <LemonSkeleton className="h-3 w-24" />
            <LemonSkeleton className="h-2 w-full" />
            <div className="flex items-center justify-between">
                <LemonSkeleton className="h-3 w-28" />
                <LemonSkeleton className="h-3 w-16" />
            </div>
        </div>
    )
}

/**
 * Runs the standard billing upgrade in place — same flow the billing page uses. The Stripe payment
 * modal is mounted globally (GlobalModals), so on click a returning customer is subscribed
 * immediately and a new one gets the card modal; either way billing reloads and this widget flips
 * to the editable subscribed state.
 */
function UpgradeButton({ product }: { product: BillingProductV2Type }): JSX.Element {
    const { billingProductLoading } = useValues(billingProductLogic({ product }))
    const { startPaymentEntryFlow } = useActions(paymentEntryLogic)

    return (
        <BillingUpgradeCTA
            type="primary"
            size="small"
            fullWidth
            center
            disableClientSideRouting
            loading={!!billingProductLoading}
            onClick={() => startPaymentEntryFlow(product, window.location.pathname + window.location.search)}
        >
            Upgrade to raise limit
        </BillingUpgradeCTA>
    )
}

function prBreakdown(freePrs: number, billablePrs: number): string {
    if (billablePrs === 0) {
        return 'Within the free tier'
    }
    const billable = `${billablePrs.toLocaleString()} billable`
    return freePrs > 0 ? `${freePrs} free + ${billable}` : billable
}

function EditLimitModal(): JSX.Element {
    const {
        isModalOpen,
        freePrs,
        pricePerPrUsd,
        estimatedPrs,
        usageBasedProduct,
        usageBasedStartDate,
        spendProduct,
        isLimitFormSubmitting,
    } = useValues(inboxUsageLogic)
    const { closeModal, submitLimitForm } = useActions(inboxUsageLogic)

    const billablePrs = estimatedPrs != null ? estimatedPrs - freePrs : 0
    const pricePerPr =
        pricePerPrUsd != null ? humanFriendlyCurrency(pricePerPrUsd, Number.isInteger(pricePerPrUsd) ? 0 : 2) : null

    return (
        <LemonModal
            isOpen={isModalOpen}
            onClose={closeModal}
            title="Billing limit"
            description="Agents pause new work once spending this month reaches the limit."
            width={460}
            footer={
                <>
                    <LemonButton type="secondary" onClick={closeModal}>
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        onClick={submitLimitForm}
                        loading={isLimitFormSubmitting}
                        data-attr="inbox-usage-save-limit"
                    >
                        Save
                    </LemonButton>
                </>
            }
        >
            <Form logic={inboxUsageLogic} formKey="limitForm" className="flex flex-col gap-3">
                <LemonField name="usd" label="Monthly limit">
                    <LemonInput type="number" min={0} step={1} prefix={<b>$</b>} autoFocus />
                </LemonField>
                {/* Per-PR pricing no longer applies once usage-based pricing has replaced it. */}
                {!spendProduct && (
                    <div className="flex flex-col gap-2 text-xs">
                        {pricePerPr != null && (
                            <span className="text-secondary">
                                {freePrs > 0
                                    ? `The first ${freePrs} PRs each month are free, then ${pricePerPr} per PR.`
                                    : `${pricePerPr} per PR.`}
                            </span>
                        )}
                        {estimatedPrs != null && (
                            <div className="flex flex-col gap-0.5 rounded bg-surface-secondary px-2 py-1.5">
                                <div className="flex items-center justify-between">
                                    <span className="text-default">PRs before agents pause</span>
                                    <span className="font-semibold text-default tabular-nums">
                                        {estimatedPrs.toLocaleString()}
                                    </span>
                                </div>
                                <span className="text-tertiary">{prBreakdown(freePrs, billablePrs)}</span>
                            </div>
                        )}
                        {usageBasedProduct && (
                            <span className="text-secondary">
                                {usageBasedStartDate
                                    ? `From ${usageBasedStartDate.format('MMMM D')}, usage-based pricing replaces per-PR pricing and keeps this limit.`
                                    : 'Usage-based pricing keeps this limit when it replaces per-PR pricing.'}
                            </span>
                        )}
                    </div>
                )}
            </Form>
        </LemonModal>
    )
}

function MonthlyLimitRow({ limit, editable }: { limit: string; editable: boolean }): JSX.Element {
    const { openModal } = useActions(inboxUsageLogic)
    return (
        <div className="flex items-center gap-2 text-xs">
            <span className="text-secondary">Monthly limit</span>
            <span className="font-medium text-default tabular-nums">{limit}</span>
            {editable && (
                <button
                    type="button"
                    onClick={openModal}
                    className="text-xs text-link hover:underline cursor-pointer bg-transparent border-0 p-0"
                    data-attr="inbox-usage-edit-limit"
                >
                    Edit
                </button>
            )}
        </div>
    )
}

/**
 * Compact PR-usage meter for the inbox agents rail: a status-coloured usage bar with credits used so far
 * alongside it, then `X / Y PRs used across your organization` on the left and `Resets <date>` on
 * the right. That count is org-wide, uncapped, and net of refunds, on the same basis as the quota
 * check. When refunds exist, a line under it names the gross count the billing page shows. On a paid
 * plan the limit is editable (and the edit affordance escalates to "Increase limit" at the cap); on the
 * free plan it shows an in-place upgrade instead. Renders nothing until billing has loaded and the
 * inbox product is present. Deliberately billing-only: the team's daily report cap lives with the
 * autonomy throttles in SelfDrivingSection, so a self-imposed cap never reads as a plan limit.
 */
export function InboxUsageWidget(): JSX.Element | null {
    const { currentTeamId } = useValues(teamLogic)
    const { trial, trialEnabled } = useValues(selfDrivingTrialLogic({ teamId: currentTeamId! }))
    const {
        product,
        spendProduct,
        spendCredits,
        isLoading,
        isSubscribed,
        canAccessBilling,
        createdPrs,
        usedPrs,
        refundedPrs,
        limitPrs,
        freePrs,
        status,
        quotaLimited,
        resetDate,
        spentUsd,
        percentage,
        customLimitUsd,
    } = useValues(inboxUsageLogic)
    const { openModal } = useActions(inboxUsageLogic)

    const paidContinuation = trial?.grant_status === 'exhausted' && !!spendProduct?.subscribed
    if (trialEnabled && trial?.enabled && trial.grant_status !== 'not_claimed' && !paidContinuation) {
        return <SelfDrivingTrialUsage />
    }

    // The server-truth pause (quotaLimited) can lead the widget's own usage math (billing data
    // lags), so the raise-the-limit affordances escalate on either signal.
    const atLimit = status === 'limit' || quotaLimited

    if (isLoading) {
        return <UsageCardSkeleton />
    }
    if (spendProduct) {
        return (
            <>
                {trialEnabled && trial?.enabled && paidContinuation && <SelfDrivingTrialUsage />}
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
                        <MonthlyLimitRow
                            limit={customLimitUsd != null ? humanFriendlyCurrency(customLimitUsd, 0) : 'No limit'}
                            editable={canAccessBilling && !quotaLimited}
                        />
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
                {canAccessBilling && spendProduct.subscribed && <EditLimitModal />}
            </>
        )
    }
    if (!product) {
        return null
    }

    // Only org admins/owners can change billing (canAccessBilling) — others get a read-only view with a hint.
    return (
        <>
            <div className="flex flex-col gap-2">
                <div className="flex items-center justify-between gap-1.5">
                    <span className="text-[13px] font-semibold text-default">Pull requests</span>
                    {!isSubscribed && (
                        <LemonTag type="muted" size="small">
                            Free plan
                        </LemonTag>
                    )}
                </div>
                <div className="flex items-center gap-2">
                    <Tooltip title={freePrs > 0 ? `The first ${freePrs} PRs each month are free` : undefined}>
                        <div className="flex-1">
                            <UsageBar percentage={percentage} status={status} />
                        </div>
                    </Tooltip>
                    {spentUsd != null && (
                        <span className="text-xs font-medium text-default tabular-nums">
                            {formatCredits(usdToCredits(spentUsd))}
                        </span>
                    )}
                </div>
                {/* Wraps rather than clips: the scope wording makes this row too wide for a narrow rail. */}
                <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 text-xs">
                    <Tooltip title="PRs agents opened across your organization this billing period, minus refunded PRs. This is the count that goes toward your limit. It can run past the limit before agents pause.">
                        {/* tabIndex so keyboard users can reach the tooltip */}
                        <span className="text-secondary tabular-nums" tabIndex={0}>
                            <span className="font-medium text-default">{usedPrs}</span>
                            {limitPrs != null ? ` / ${limitPrs}` : ''} PRs used across your organization
                        </span>
                    </Tooltip>
                    {resetDate && (
                        <span className="text-tertiary tabular-nums">Resets {resetDate.format('MMM D')}</span>
                    )}
                </div>
                {/* In dollars, because the PR count above needs a per-PR price that not every plan has. */}
                {isSubscribed && (
                    <MonthlyLimitRow
                        limit={
                            customLimitUsd != null
                                ? humanFriendlyCurrency(customLimitUsd, 0)
                                : limitPrs != null
                                  ? `${limitPrs} PRs`
                                  : 'No limit'
                        }
                        editable={canAccessBilling && !atLimit}
                    />
                )}
                {/* Your billing page counts every created PR, so this line explains why it shows more. */}
                {refundedPrs > 0 && (
                    <span className="text-xs text-tertiary tabular-nums">
                        {createdPrs} created, {refundedPrs} refunded. Refunded PRs don't count toward your limit.
                    </span>
                )}
                {quotaLimited && (
                    <span className="text-xs font-medium text-danger">
                        New work is paused until the limit is raised or usage resets. Work already underway will finish.
                    </span>
                )}
                {canAccessBilling ? (
                    !isSubscribed ? (
                        <UpgradeButton product={product} />
                    ) : (
                        atLimit && (
                            <LemonButton
                                type="primary"
                                size="small"
                                fullWidth
                                center
                                onClick={openModal}
                                data-attr="inbox-usage-increase-limit"
                            >
                                Increase limit
                            </LemonButton>
                        )
                    )
                ) : (
                    (!isSubscribed || atLimit) && (
                        <span className="text-xs text-muted">
                            {isSubscribed
                                ? 'Contact an organization admin to raise the limit.'
                                : 'Contact an organization admin to upgrade.'}
                        </span>
                    )
                )}
            </div>
            {canAccessBilling && <EditLimitModal />}
        </>
    )
}
