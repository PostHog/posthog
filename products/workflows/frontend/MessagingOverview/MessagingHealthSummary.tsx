import clsx from 'clsx'

import { LemonBanner, LemonTag, LemonTagType } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type {
    MessagingAttentionReasonEnumApi,
    MessagingCountsApi,
    MessagingHealthApi,
    MessagingHealthStatusEnumApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { MessagingDeliverabilityBar } from './MessagingDeliverabilityBar'
import { ATTENTION_REASON_LABELS } from './messagingMetrics'

const PROJECT_REASON_LABELS: Record<MessagingAttentionReasonEnumApi, string> = {
    ...ATTENTION_REASON_LABELS,
    email_sending_paused: 'Email sending is paused for this project.',
    workflow_email_paused: 'PostHog paused email for at least one workflow.',
}

const STATUS_TAGS: Record<MessagingHealthStatusEnumApi, { label: string; type: LemonTagType }> = {
    healthy: { label: 'Healthy', type: 'success' },
    warning: { label: 'Needs attention', type: 'warning' },
    critical: { label: 'At risk', type: 'danger' },
    no_data: { label: 'No emails sent', type: 'muted' },
}

function RateCard({
    label,
    rate,
    limit,
    help,
}: {
    label: string
    rate: number | null
    limit: number | null
    help: string
}): JSX.Element {
    return (
        <div className="flex flex-col gap-0.5 rounded bg-surface-secondary p-2.5">
            <span className="text-xs text-secondary">{label}</span>
            <span
                className={clsx(
                    'text-lg font-semibold tabular-nums',
                    rate !== null && limit !== null && rate >= limit && 'text-danger'
                )}
            >
                {rate === null ? '-' : percentage(rate, 2)}
            </span>
            <span className="text-xs text-tertiary">{help}</span>
        </div>
    )
}

export function MessagingHealthSummary({
    health,
    totals,
}: {
    health: MessagingHealthApi
    totals: MessagingCountsApi
}): JSX.Element {
    const status = STATUS_TAGS[health.status]
    const reasons = health.email_sending_paused
        ? health.status_reasons.filter((reason) => reason !== 'email_sending_paused')
        : health.status_reasons
    const allowance = health.sending_allowance

    return (
        <div className="flex flex-col gap-3">
            <div className="flex flex-wrap items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Messaging health</h3>
                <LemonTag type={status.type}>{status.label}</LemonTag>
            </div>
            {health.email_sending_paused && (
                <LemonBanner type="error">
                    Email sending is paused for this project. Check your reputation settings to resume it.
                </LemonBanner>
            )}
            {reasons.length > 0 && (
                <ul className="m-0 flex list-disc flex-col gap-0.5 pl-4 text-xs text-secondary">
                    {reasons.map((reason) => (
                        <li key={reason}>{PROJECT_REASON_LABELS[reason]}</li>
                    ))}
                </ul>
            )}
            {allowance && (
                <div className="flex flex-col gap-1">
                    <div className="flex flex-wrap items-baseline justify-between gap-x-2 text-xs">
                        <span className="font-medium">{`Tier ${allowance.tier} daily email limit`}</span>
                        <span className="tabular-nums text-secondary">
                            {allowance.emails_per_day === null
                                ? `${humanFriendlyNumber(allowance.emails_sent_last_day)} sent, no limit`
                                : `${humanFriendlyNumber(allowance.emails_sent_last_day)} of ${humanFriendlyNumber(allowance.emails_per_day)} in the last 24 hours`}
                        </span>
                    </div>
                    {allowance.emails_per_day !== null && (
                        <LemonProgress
                            percent={Math.min(100, (allowance.emails_sent_last_day / allowance.emails_per_day) * 100)}
                        />
                    )}
                </div>
            )}
            <div className="flex flex-col gap-2">
                <RateCard
                    label="Hard bounce rate"
                    rate={health.hard_bounce_rate}
                    limit={health.max_bounce_rate}
                    help={`Emails the recipient's server refused for good. Sending is at risk from ${percentage(health.max_bounce_rate, 1)}.`}
                />
                <RateCard
                    label="Spam complaint rate"
                    rate={health.complaint_rate}
                    limit={health.max_complaint_rate}
                    help={`Emails people marked as spam. Sending is at risk from ${percentage(health.max_complaint_rate, 2)}.`}
                />
                <RateCard
                    label="Failure rate"
                    rate={health.failure_rate}
                    limit={null}
                    help="Emails that could not be sent, for example because of a bad address."
                />
            </div>
            <MessagingDeliverabilityBar totals={totals} />
        </div>
    )
}
