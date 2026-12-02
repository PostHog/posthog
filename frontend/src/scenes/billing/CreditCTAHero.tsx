import { useActions, useValues } from 'kea'

import * as burningMoneyHogPng from '@posthog/brand/hoggies/png/burning-money'
import { IconX } from '@posthog/icons'
import { LemonButton, LemonDivider, LemonSkeleton } from '@posthog/lemon-ui'

import { pngHoggie } from 'lib/brand/hoggies'
import { billingLogic, creditPurchasePhase } from 'lib/logic/billing/billingLogic'

import { PurchaseCreditsModal } from './PurchaseCreditsModal'

const HedgehogBurningMoney = pngHoggie(burningMoneyHogPng)

export const CreditCTAHero = (): JSX.Element | null => {
    const {
        billing,
        creditOverview,
        creditPurchaseRetrying,
        isPurchaseCreditsModalOpen,
        isCreditCTAHeroDismissed,
        computedDiscount,
        showCreditCTAHero,
        isExternallyBilled,
    } = useValues(billingLogic)
    const { showPurchaseCreditsModal, toggleCreditCTAHeroDismissed, retryCreditPurchase } = useActions(billingLogic)
    const { estimatedMonthlyCreditAmountUsd } = useValues(billingLogic)
    const purchase = creditOverview.purchase
    const phase = creditPurchasePhase(purchase?.status)
    const preparing = phase === 'preparing'
    const blocked = phase === 'retryable' || phase === 'attention' || phase === 'closed'
    const creditInvoiceUrl = isExternallyBilled
        ? billing?.external_billing_provider_invoices_url
        : creditOverview.invoice_url

    if (!showCreditCTAHero) {
        return null
    }

    if (isCreditCTAHeroDismissed) {
        return (
            <div className="absolute top-0 right-0 z-10">
                <div
                    className="cursor-pointer border border-accent rounded-lg pr-3 pl-2 py-1 hover:bg-accent-highlight-secondary transition-colors group"
                    onClick={() => toggleCreditCTAHeroDismissed(false)}
                >
                    <span className="flex items-center gap-1.5">
                        <HedgehogBurningMoney
                            className="w-8 h-8 group-hover:animate-bounce"
                            style={{ animationDuration: '0.75s' }}
                        />
                        <span>Get {computedDiscount! * 100}% off</span>
                    </span>
                </div>
            </div>
        )
    }

    return (
        <div className="relative rounded-lg bg-surface-primary border mb-2">
            <div className="absolute top-2 right-2 z-10">
                <LemonButton
                    icon={<IconX className="w-4 h-4" />}
                    size="small"
                    onClick={() => toggleCreditCTAHeroDismissed(true)}
                    aria-label="Close"
                />
            </div>
            <div className="@container p-4 relative">
                <div className="flex gap-6 mb-4">
                    <div className="flex-1">
                        {creditOverview.status === 'pending' && (preparing || blocked) && (
                            <>
                                <h2 className="mb-0">
                                    {phase === 'closed'
                                        ? 'Your credit invoice was closed'
                                        : blocked
                                          ? 'Your credit purchase needs attention'
                                          : 'Preparing your credit invoice'}
                                </h2>
                                <p className="mt-2 mb-0">
                                    {purchase?.message ||
                                        (phase === 'closed'
                                            ? 'Refresh billing to check whether you can start another purchase.'
                                            : 'You can leave this page. Your invoice will appear here when it is ready.')}
                                </p>
                                {phase === 'retryable' && (
                                    <LemonButton
                                        className="mt-4"
                                        type="secondary"
                                        loading={creditPurchaseRetrying}
                                        onClick={retryCreditPurchase}
                                    >
                                        Retry purchase
                                    </LemonButton>
                                )}
                            </>
                        )}
                        {creditOverview.status === 'pending' && !preparing && !blocked && (
                            <>
                                <h1 className="mb-0">Your credit invoice is ready</h1>
                                <p className="mt-2 mb-0">
                                    Your credits will be ready within 24 hours of payment.{' '}
                                    {creditOverview.collection_method === 'send_invoice' ? (
                                        <>
                                            You'll receive an email with a link to pay the invoice. Please make sure to
                                            pay that as soon as possible so we can apply the credits to your account.
                                        </>
                                    ) : (
                                        <>We'll charge your card on file and we'll email you if there are any issues!</>
                                    )}
                                </p>
                            </>
                        )}
                        {creditOverview.status === 'none' && (
                            <>
                                <h2 className="mb-0">
                                    Stop burning money.{' '}
                                    <span className="text-success-light">
                                        Prepay and save{' '}
                                        {computedDiscount !== null ? (
                                            computedDiscount * 100
                                        ) : (
                                            <LemonSkeleton className="inline-block h-5 w-18 rounded align-text-bottom" />
                                        )}
                                        %
                                    </span>{' '}
                                    over the next 12 months.
                                </h2>
                                <p className="mt-2 mb-0">
                                    Based on your usage, your monthly bill is forecasted to be an average of{' '}
                                    {estimatedMonthlyCreditAmountUsd === null ? (
                                        <LemonSkeleton className="inline-block h-4 w-18 rounded align-text-bottom" />
                                    ) : (
                                        <strong>${estimatedMonthlyCreditAmountUsd.toFixed(0)}/month</strong>
                                    )}{' '}
                                    over the next year.
                                </p>
                                <p className="mt-2 mb-0">
                                    This qualifies you for a{' '}
                                    {estimatedMonthlyCreditAmountUsd === null ? (
                                        <LemonSkeleton className="inline-block h-4 w-18 rounded align-text-bottom" />
                                    ) : (
                                        <strong>{computedDiscount! * 100}% discount</strong>
                                    )}{' '}
                                    by pre-purchasing usage credits. Which gives you a net savings of{' '}
                                    {estimatedMonthlyCreditAmountUsd === null ? (
                                        <LemonSkeleton className="inline-block h-4 w-18 rounded align-text-bottom" />
                                    ) : (
                                        <strong>
                                            $
                                            {Math.round(
                                                estimatedMonthlyCreditAmountUsd * computedDiscount! * 12
                                            ).toLocaleString('en-US', {
                                                minimumFractionDigits: 0,
                                                maximumFractionDigits: 0,
                                            })}
                                        </strong>
                                    )}{' '}
                                    over the next year.
                                </p>
                                <p className="mt-2 mb-0">Ready to save money on your PostHog usage?</p>
                            </>
                        )}
                    </div>
                    <div className="flex flex-col justify-center items-end w-30">
                        <HedgehogBurningMoney className="w-full h-auto" />
                        {creditOverview.status === 'pending' && creditInvoiceUrl && (
                            <LemonButton
                                type="primary"
                                onClick={() => window.open(creditInvoiceUrl, '_blank')}
                                className="w-30 mt-4"
                            >
                                {isExternallyBilled ? 'View invoices' : 'View invoice'}
                            </LemonButton>
                        )}
                        {creditOverview.status === 'none' && (
                            <LemonButton
                                type="primary"
                                status="alt"
                                onClick={() => showPurchaseCreditsModal(true)}
                                className="w-30 mt-4"
                            >
                                Learn more
                            </LemonButton>
                        )}
                    </div>
                </div>

                {creditOverview.status === 'none' && (
                    <>
                        <LemonDivider className="my-3" />
                        <div className="flex items-center justify-between gap-6">
                            <p className="mb-0 flex-1">
                                <strong>Also available:</strong> Our Enterprise tier offers dedicated support in a
                                private Slack channel, personalized training, and most importantly, free merch.
                            </p>
                            <LemonButton
                                type="primary"
                                to="mailto:sales@posthog.com?subject=Let's talk enterprise!"
                                className="w-30"
                            >
                                Talk to sales
                            </LemonButton>
                        </div>
                    </>
                )}
            </div>
            {isPurchaseCreditsModalOpen && <PurchaseCreditsModal />}
        </div>
    )
}
