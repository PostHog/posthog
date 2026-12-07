import { useActions, useValues } from 'kea'

import { LemonButton, LemonSkeleton, Tooltip } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { LemonProgress } from 'lib/lemon-ui/LemonProgress'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import { workflowsReputationLogic } from '../../../Workflows/Reputation/workflowsReputationLogic'

/** Today's sends against the daily allowance, and how close the project is to the next step up. */
export function WarmUpCard(): JSX.Element | null {
    const { sendingAllowance, reputationResponse, reputationResponseLoading, canRequestSendingTierIncrease } =
        useValues(workflowsReputationLogic)
    const { requestSendingTierIncrease } = useActions(workflowsReputationLogic)

    if (reputationResponse === null && reputationResponseLoading) {
        return <LemonSkeleton className="h-40 w-full" />
    }
    if (!sendingAllowance?.enforced) {
        return null
    }
    const allowance = sendingAllowance
    const used = Math.min(allowance.emails_sent_last_day, allowance.emails_per_day)
    const usedPercent = (used / Math.max(allowance.emails_per_day, 1)) * 100
    const next = allowance.next_tier
    const canAsk = canRequestSendingTierIncrease && allowance.tier < allowance.max_tier

    return (
        <section
            className="flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-hub-warm-up"
        >
            <div className="flex flex-wrap items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Warm-up</h3>
                <span className="text-xs text-secondary">{`Step ${allowance.tier} of ${allowance.max_tier}`}</span>
                {canAsk && (
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        className="ml-auto"
                        onClick={() => requestSendingTierIncrease(allowance)}
                        data-attr="messaging-hub-warm-up-request"
                    >
                        Request a higher allowance
                    </LemonButton>
                )}
            </div>
            <div className="flex flex-col gap-1">
                <div className="flex items-baseline justify-between gap-2 text-sm">
                    <span className="font-semibold tabular-nums">
                        {`${humanFriendlyNumber(allowance.emails_sent_last_day)} of ${humanFriendlyNumber(allowance.emails_per_day)}`}
                    </span>
                    <span className="text-xs text-secondary">emails in the last 24 hours</span>
                </div>
                <Tooltip title="Emails above the allowance are not dropped. They are sent later.">
                    <div
                        className="flex h-2.5 w-full overflow-hidden rounded-full bg-fill-secondary"
                        role="img"
                        aria-label={`${Math.round(usedPercent)}% of today's allowance used`}
                    >
                        <div
                            className={
                                usedPercent >= 100 ? 'bg-danger' : usedPercent >= 80 ? 'bg-warning' : 'bg-accent'
                            }
                            style={{ width: `${usedPercent}%` }}
                        />
                    </div>
                </Tooltip>
                <span className="text-xs text-tertiary">
                    {`Largest batch audience: ${humanFriendlyNumber(allowance.max_batch_audience)}`}
                </span>
            </div>
            {next ? (
                <div className="flex flex-col gap-1" data-attr="messaging-hub-warm-up-next">
                    <span className="text-sm">
                        {`Next step: ${humanFriendlyNumber(next.emails_per_day)} emails a day`}
                    </span>
                    <LemonProgress percent={(next.days_reached / Math.max(next.days_required, 1)) * 100} />
                    <span className="text-xs text-secondary">
                        {`${next.days_reached} of ${next.days_required} days with at least ${humanFriendlyNumber(next.daily_target)} emails and low bounce and spam complaint rates`}
                        {dayjs(next.not_before).isAfter(dayjs())
                            ? `, can go up from ${dayjs(next.not_before).format('MMM D')}`
                            : ''}
                    </span>
                </div>
            ) : (
                <span className="text-xs text-secondary">
                    {allowance.tier >= allowance.max_tier
                        ? 'You have the highest allowance.'
                        : 'PostHog set this allowance for your project, so it does not change on its own.'}
                </span>
            )}
        </section>
    )
}
