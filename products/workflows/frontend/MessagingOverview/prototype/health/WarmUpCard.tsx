// PROTOTYPE (throwaway): the split warm-up bar from prototype/sending-limits-ux, on the real allowance. The left half
// is today's use of the allowance, the right half the clean days that unlock the next step, so the warm-up never
// reads as how much of today is used. "Request a higher allowance" opens the real support request.
import clsx from 'clsx'
import { useActions, useValues } from 'kea'

import { IconCheck, IconTrending, IconWarning } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { IconTrendingDown } from 'lib/lemon-ui/icons'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import { workflowsReputationLogic } from '../../../Workflows/Reputation/workflowsReputationLogic'
import { reputationResponseLogic } from './reputationResponseLogic'

const REASONS: Record<string, string> = {
    clean_and_used: 'clean sending record',
    trusted_account: 'trusted account',
    inactive: 'no recent sends',
    rates_above_threshold: 'bounces or complaints over the limit',
    workflow_auto_paused: 'a workflow was paused',
    ses_reputation_high: 'reputation risk at the email provider',
    ses_tenant_paused: 'sending paused at the email provider',
    staff_suspension: 'paused by PostHog',
    staff_set: 'set by PostHog',
}

function RateRow({ label, rate, limit }: { label: string; rate: number; limit: number }): JSX.Element {
    const over = rate > limit
    return (
        <div className="flex items-center justify-between gap-3 text-sm">
            <span>{label}</span>
            <span className="flex items-center gap-2 tabular-nums">
                <span className={over ? 'font-semibold text-danger' : undefined}>{percentage(rate, 2, true)}</span>
                <span className="text-xs text-secondary">limit {percentage(limit, 2, true)}</span>
                {over ? <IconWarning className="text-danger" /> : <IconCheck className="text-success" />}
            </span>
        </div>
    )
}

export function WarmUpCard(): JSX.Element {
    const { sendingAllowance: allowance, reputationResponseLoading } = useValues(reputationResponseLogic)
    const { canRequestSendingTierIncrease } = useValues(workflowsReputationLogic)
    const { requestSendingTierIncrease } = useActions(workflowsReputationLogic)

    if (!allowance) {
        return (
            <section
                className="flex flex-col gap-2 rounded-lg border bg-surface-primary p-4"
                data-attr="prototype-warm-up"
            >
                <h3 className="m-0 text-base font-semibold">Sending warm-up</h3>
                {reputationResponseLoading ? (
                    <LemonSkeleton className="h-24" />
                ) : (
                    <span className="text-sm text-secondary">This project has no sending allowance to show yet.</span>
                )}
            </section>
        )
    }

    const cap = allowance.emails_per_day
    const sent = allowance.emails_sent_last_day
    const used = cap > 0 ? Math.min(1, sent / cap) : 0
    const next = allowance.next_tier
    const rates = allowance.recent_rates

    return (
        <section className="flex flex-col gap-4 rounded-lg border bg-surface-primary p-4" data-attr="prototype-warm-up">
            <div className="flex flex-wrap items-center gap-2">
                <h3 className="m-0 text-base font-semibold">Sending warm-up</h3>
                <LemonTag type={next ? 'primary' : 'success'}>
                    {next ? `Step ${allowance.tier} of ${allowance.max_tier}` : 'Fully warmed up'}
                </LemonTag>
                {!allowance.enforced && <LemonTag type="muted">Measured, not enforced</LemonTag>}
                {canRequestSendingTierIncrease && (
                    <LemonButton
                        size="small"
                        type="secondary"
                        className="ml-auto"
                        onClick={() => requestSendingTierIncrease(allowance)}
                        data-attr="prototype-request-allowance"
                    >
                        Request a higher allowance
                    </LemonButton>
                )}
            </div>
            <div className="flex flex-col gap-1">
                <span className="text-2xl font-semibold tabular-nums">{humanFriendlyNumber(cap)} emails a day</span>
                <span className="text-xs text-secondary">
                    Emails over the allowance wait and go out the next day. Nothing is dropped.
                </span>
            </div>
            <div className="flex gap-1.5" data-attr="prototype-warm-up-split">
                <div className="flex flex-[3] flex-col gap-1">
                    <div className="flex justify-between text-xs">
                        <span className="text-secondary">Today</span>
                        <span className="tabular-nums">
                            {humanFriendlyNumber(sent)} of {humanFriendlyNumber(cap)}
                        </span>
                    </div>
                    <div className="h-2.5 overflow-hidden rounded-l-full bg-fill-tertiary">
                        <div
                            className={clsx(
                                'h-full rounded-l-full',
                                used >= 0.9 ? 'bg-danger' : used >= 0.7 ? 'bg-warning' : 'bg-accent'
                            )}
                            style={{ width: `${Math.max(used * 100, sent > 0 ? 1 : 0)}%` }}
                        />
                    </div>
                </div>
                <div className="flex flex-[2] flex-col gap-1">
                    <div className="flex justify-between text-xs">
                        <span className="text-secondary">
                            {next ? `To ${humanFriendlyNumber(next.emails_per_day)} a day` : 'Top step'}
                        </span>
                        {next && (
                            <span className="tabular-nums">
                                {next.days_reached} of {next.days_required} days
                            </span>
                        )}
                    </div>
                    <div className="flex h-2.5 gap-0.5">
                        {Array.from({ length: next?.days_required ?? 1 }, (_, index) => (
                            <span
                                key={index}
                                className={clsx(
                                    'flex-1 last:rounded-r-full',
                                    !next || index < next.days_reached ? 'bg-success' : 'bg-fill-tertiary'
                                )}
                            />
                        ))}
                    </div>
                </div>
            </div>
            {next && (
                <span className="text-xs text-secondary">
                    Send at least {humanFriendlyNumber(next.daily_target)} emails on{' '}
                    {next.days_required - next.days_reached} more days with few bounces and spam complaints. The next
                    step comes{' '}
                    {dayjs(next.not_before).isAfter(dayjs())
                        ? `from ${dayjs(next.not_before).format('MMM D')}`
                        : 'after that'}
                    .
                </span>
            )}
            {rates && (
                <div className="flex flex-col gap-1.5 border-t pt-3">
                    <span className="text-xs text-secondary">The last {rates.window_days} days decide every move</span>
                    <RateRow label="Bounces" rate={rates.bounce_rate} limit={rates.max_bounce_rate} />
                    <RateRow label="Spam complaints" rate={rates.complaint_rate} limit={rates.max_complaint_rate} />
                </div>
            )}
            {allowance.recent_changes.length > 0 && (
                <div className="flex flex-col gap-1 border-t pt-3">
                    <span className="text-xs text-secondary">Why your allowance changed</span>
                    {allowance.recent_changes.slice(0, 3).map((change) => (
                        <div key={change.changed_at} className="flex items-center gap-2 text-sm">
                            <span className="w-14 shrink-0 text-xs text-secondary">
                                {dayjs(change.changed_at).format('MMM D')}
                            </span>
                            {change.emails_per_day < change.previous_emails_per_day ? (
                                <IconTrendingDown className="text-danger" />
                            ) : (
                                <IconTrending className="text-success" />
                            )}
                            <span>
                                {humanFriendlyNumber(change.previous_emails_per_day)} →{' '}
                                {humanFriendlyNumber(change.emails_per_day)} a day,{' '}
                                <span className="text-secondary">{REASONS[change.reason] ?? change.reason}</span>
                            </span>
                        </div>
                    ))}
                </div>
            )}
        </section>
    )
}
