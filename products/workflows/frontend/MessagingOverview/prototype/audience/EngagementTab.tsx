// PROTOTYPE (throwaway): how the audience engages, in the shape of #110502. Tiles for reach and engagement, the
// email totals of the range, and how the audience splits into reachable, unsubscribed and bounced.
import { useValues } from 'kea'

import { LemonSkeleton, Tooltip } from '@posthog/lemon-ui'

import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { ratio } from '../../messagingMetrics'
import { messagingOverviewLogic } from '../../messagingOverviewLogic'
import { useAudienceData } from './audienceData'

function Tile({
    label,
    value,
    detail,
    dataAttr,
}: {
    label: string
    value: string
    detail: string
    dataAttr?: string
}): JSX.Element {
    return (
        <div className="flex min-w-0 flex-col gap-1 rounded-lg border bg-surface-primary p-4" data-attr={dataAttr}>
            <span className="truncate text-xs text-secondary">{label}</span>
            <span className="text-2xl font-semibold tabular-nums">{value}</span>
            <span className="truncate text-xs text-tertiary">{detail}</span>
        </div>
    )
}

function rate(part: number, whole: number): string {
    const value = ratio(part, whole)
    return value === null ? '-' : percentage(value, 1)
}

function Totals({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { totals } = overview
    const rows = [
        { label: 'Sent', value: totals.email_sent },
        { label: 'Delivered', value: totals.email_delivered },
        { label: 'Opened', value: totals.email_opened },
        { label: 'Clicked', value: totals.email_clicked },
        { label: 'Bounced', value: totals.email_bounced },
        { label: 'Marked as spam', value: totals.email_complained },
    ]
    return (
        <section
            className="flex flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="prototype-email-totals"
        >
            <h3 className="m-0 text-base font-semibold">Email totals</h3>
            <div className="grid grid-cols-3 gap-3 @min-[64rem]/main-content:grid-cols-6">
                {rows.map((row) => (
                    <div key={row.label} className="flex flex-col">
                        <span className="text-xs text-secondary">{row.label}</span>
                        <span className="text-lg font-semibold tabular-nums">{humanFriendlyNumber(row.value)}</span>
                        {row.label !== 'Sent' && (
                            <span className="text-xs text-tertiary">{rate(row.value, totals.email_sent)}</span>
                        )}
                    </div>
                ))}
            </div>
        </section>
    )
}

export function EngagementTab(): JSX.Element {
    const { overview, params } = useValues(messagingOverviewLogic)
    const { recipients, totalPeople, totals } = useAudienceData('')
    const reachable = recipients?.filter((recipient) => recipient.channels.length > 0).length ?? 0
    const shown = recipients?.length ?? 0
    const parts = totals
        ? [
              { key: 'reachable', label: 'Reachable', value: reachable, className: 'bg-success' },
              { key: 'unsubscribed', label: 'Unsubscribed', value: totals.optedOut, className: 'bg-warning' },
              { key: 'bounced', label: 'Bounced or suppressed', value: totals.suppressed, className: 'bg-danger' },
          ]
        : []
    const partTotal = parts.reduce((sum, part) => sum + part.value, 0)

    return (
        <div className="flex flex-col gap-4" data-attr="prototype-audience-engagement">
            {!totals || recipients === null ? (
                <LemonSkeleton className="h-28" />
            ) : (
                <div className="grid grid-cols-2 gap-3 @min-[64rem]/main-content:grid-cols-4">
                    <Tile
                        label="People"
                        value={humanFriendlyNumber(totalPeople ?? shown)}
                        detail={`${humanFriendlyNumber(reachable)} of the first ${shown} reachable`}
                        dataAttr="prototype-engagement-people"
                    />
                    <Tile
                        label="Opened in 30 days"
                        value={rate(totals.opened, totals.emailsSent)}
                        detail={`${humanFriendlyNumber(totals.opened)} of ${humanFriendlyNumber(totals.emailsSent)} emails`}
                    />
                    <Tile
                        label="Clicked in 30 days"
                        value={rate(totals.clicked, totals.emailsSent)}
                        detail={`${humanFriendlyNumber(totals.clicked)} emails with a click`}
                    />
                    <Tile
                        label="Unsubscribed"
                        value={humanFriendlyNumber(totals.optedOut)}
                        detail={`${humanFriendlyNumber(totals.suppressed)} more suppressed after bounces`}
                    />
                </div>
            )}
            {overview && <Totals overview={overview} />}
            <section
                className="flex flex-col gap-3 rounded-lg border bg-surface-primary p-4"
                data-attr="prototype-reach-split"
            >
                <div className="flex items-center gap-2">
                    <h3 className="m-0 text-base font-semibold">Who you can reach</h3>
                    <span className="text-xs text-tertiary">Reachable counts the first {shown} people</span>
                </div>
                <div className="flex h-3 overflow-hidden rounded-full bg-fill-tertiary">
                    {partTotal > 0 &&
                        parts.map((part) => (
                            <Tooltip key={part.key} title={`${part.label}: ${humanFriendlyNumber(part.value)}`}>
                                <span
                                    className={part.className}
                                    style={{ width: `${(part.value / partTotal) * 100}%` }}
                                />
                            </Tooltip>
                        ))}
                </div>
                <div className="flex flex-wrap gap-4 text-xs">
                    {parts.map((part) => (
                        <span key={part.key} className="flex items-center gap-1.5">
                            <span className={`size-2 rounded-full ${part.className}`} />
                            {part.label}
                            <span className="font-semibold tabular-nums">{humanFriendlyNumber(part.value)}</span>
                        </span>
                    ))}
                </div>
                <span className="text-xs text-tertiary">Email totals cover {params.dateRange}.</span>
            </section>
        </div>
    )
}
