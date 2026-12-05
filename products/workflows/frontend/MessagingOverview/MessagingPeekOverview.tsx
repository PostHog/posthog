import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingDelta } from './MessagingDelta'
import { MessagingMetricCell } from './MessagingMetricCell'
import { ATTENTION_REASON_LABELS, bounceRate, clickRate, openRate, sentCount } from './messagingMetrics'

function rateText(rate: number | null): string | null {
    return rate === null ? null : percentage(rate, 1)
}

export function MessagingPeekOverview({ message }: { message: MessagingMessageApi }): JSX.Element {
    const { counts } = message
    const metrics = [
        {
            label: 'Sent',
            value: humanFriendlyNumber(sentCount(counts)),
            series: message.sent_series,
            extra: <MessagingDelta deltaPct={message.sent_delta_pct} />,
        },
        { label: 'Bounce rate', value: rateText(bounceRate(counts)), series: message.bounce_series },
        { label: 'Open rate', value: rateText(openRate(counts)), series: message.open_series },
        { label: 'Click rate', value: rateText(clickRate(counts)), series: message.click_series },
        { label: 'Conversions', value: humanFriendlyNumber(counts.workflow_conversions), series: null },
    ]
    const funnel = [
        { label: 'Emails sent', value: counts.email_sent },
        { label: 'Delivered', value: counts.email_delivered },
        { label: 'Opened', value: counts.email_opened },
        { label: 'Clicked', value: counts.email_clicked },
        { label: 'Bounced', value: counts.email_bounced },
        { label: 'Spam complaints', value: counts.email_complained },
        { label: 'Failed', value: counts.email_failed + counts.push_failed },
        { label: 'Push sent', value: counts.push_sent },
        { label: 'Push opened', value: counts.push_opened },
        { label: 'No eligible device', value: counts.push_skipped },
    ]

    return (
        <div className="flex flex-col gap-4" data-attr="messaging-overview-peek-overview">
            {message.needs_attention && (
                <ul className="m-0 flex list-disc flex-col gap-0.5 rounded bg-surface-secondary py-2 pr-3 pl-7 text-sm">
                    {message.attention_reasons.map((reason) => (
                        <li key={reason}>{ATTENTION_REASON_LABELS[reason]}</li>
                    ))}
                </ul>
            )}
            <div className="grid grid-cols-2 gap-3 @min-[48rem]/main-content:grid-cols-5">
                {metrics.map((metric) => (
                    <div key={metric.label} className="flex flex-col gap-1 rounded border p-3">
                        <span className="text-xs text-secondary">{metric.label}</span>
                        <MessagingMetricCell value={metric.value} series={metric.series} extra={metric.extra} />
                    </div>
                ))}
            </div>
            <dl className="m-0 grid grid-cols-2 gap-x-6 gap-y-1 text-sm @min-[48rem]/main-content:grid-cols-4">
                {funnel
                    .filter(({ value }) => value > 0)
                    .map(({ label, value }) => (
                        <div key={label} className="flex justify-between gap-2 border-b py-1">
                            <dt className="text-secondary">{label}</dt>
                            <dd className="m-0 font-semibold tabular-nums">{humanFriendlyNumber(value)}</dd>
                        </div>
                    ))}
            </dl>
        </div>
    )
}
