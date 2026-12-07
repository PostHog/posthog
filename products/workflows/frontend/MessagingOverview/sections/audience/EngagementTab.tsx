import { useMountedLogic, useValues } from 'kea'

import { LemonSkeleton, LemonTable, LemonTableColumns, Tooltip } from '@posthog/lemon-ui'

import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { TransactionalEmailStatsRowApi } from 'products/messaging/frontend/generated/api.schemas'
import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { RANGE_LABELS } from '../../hubUrl'
import { bounceRate, clickRate, openRate, ratio } from '../../messagingMetrics'
import { messagingOverviewLogic } from '../../messagingOverviewLogic'
import { Counter, engagementLogic } from './engagementLogic'

function StatTile({
    label,
    value,
    help,
    'data-attr': dataAttr,
}: {
    label: string
    value: string | JSX.Element
    help: string
    'data-attr': string
}): JSX.Element {
    return (
        <Tooltip title={help}>
            <div
                className="flex min-w-0 flex-col gap-0.5 rounded-lg border bg-surface-primary px-3 py-2.5"
                data-attr={dataAttr}
            >
                <span className="truncate text-xs text-secondary">{label}</span>
                <span className="text-xl font-semibold tabular-nums">{value}</span>
            </div>
        </Tooltip>
    )
}

function counterText(counter: Counter | undefined, loading: boolean): string | JSX.Element {
    if (!counter) {
        return loading ? <LemonSkeleton className="h-6 w-16" /> : '-'
    }
    if (counter.status === 'ready') {
        return humanFriendlyNumber(counter.count)
    }
    return counter.status === 'forbidden' ? 'No access' : '-'
}

const rateText = (rate: number | null): string => (rate === null ? '-' : percentage(rate, 1))

const STATS_COLUMNS: LemonTableColumns<TransactionalEmailStatsRowApi> = [
    {
        title: 'Email',
        key: 'label',
        render: (_, row) => (
            <span className="ph-no-capture block max-w-[20rem] truncate font-semibold" title={row.label}>
                {row.label}
            </span>
        ),
    },
    { title: 'Sent', key: 'sent', align: 'right', render: (_, row) => humanFriendlyNumber(row.sent) },
    {
        title: 'Delivered',
        key: 'delivered',
        align: 'right',
        render: (_, row) => rateText(ratio(row.delivered, row.sent)),
    },
    { title: 'Opened', key: 'opened', align: 'right', render: (_, row) => rateText(ratio(row.opened, row.sent)) },
    { title: 'Clicked', key: 'clicked', align: 'right', render: (_, row) => rateText(ratio(row.clicked, row.sent)) },
    { title: 'Bounced', key: 'bounced', align: 'right', render: (_, row) => rateText(ratio(row.bounced, row.sent)) },
    {
        title: 'Marked as spam',
        key: 'complained',
        align: 'right',
        render: (_, row) => rateText(ratio(row.complained, row.sent)),
    },
]

export function EngagementTab({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    useMountedLogic(engagementLogic)
    const { counters, countersLoading, templateStats, templateStatsLoading } = useValues(engagementLogic)
    const { hub } = useValues(messagingOverviewLogic)
    const totals = overview.totals

    return (
        <div className="flex flex-col gap-4" data-attr="messaging-hub-engagement">
            <div className="flex flex-col gap-2">
                <h3 className="m-0 text-sm font-semibold">{`Engagement, ${RANGE_LABELS[hub.range].toLowerCase()}`}</h3>
                <div className="grid grid-cols-2 gap-2 @min-[48rem]/main-content:grid-cols-4">
                    <StatTile
                        label="Emails sent"
                        value={humanFriendlyNumber(totals.email_sent)}
                        help="Emails sent from every message in this range."
                        data-attr="messaging-hub-engagement-sent"
                    />
                    <StatTile
                        label="Open rate"
                        value={rateText(openRate(totals))}
                        help="Opens per email sent with tracking on, plus push opens per push sent."
                        data-attr="messaging-hub-engagement-open"
                    />
                    <StatTile
                        label="Click rate"
                        value={rateText(clickRate(totals))}
                        help="Link clicks per email sent with tracking on."
                        data-attr="messaging-hub-engagement-click"
                    />
                    <StatTile
                        label="Bounce rate"
                        value={rateText(bounceRate(totals))}
                        help="Emails that bounced, per email sent."
                        data-attr="messaging-hub-engagement-bounce"
                    />
                </div>
            </div>
            <div className="flex flex-col gap-2">
                <h3 className="m-0 text-sm font-semibold">Audience</h3>
                <div className="grid grid-cols-1 gap-2 @min-[48rem]/main-content:grid-cols-3">
                    <StatTile
                        label="People"
                        value={counterText(counters?.people, countersLoading)}
                        help="People in this project."
                        data-attr="messaging-hub-engagement-people"
                    />
                    <StatTile
                        label="Opted out"
                        value={counterText(counters?.optedOut, countersLoading)}
                        help="Recipients who opted out of all marketing messages or of a topic."
                        data-attr="messaging-hub-engagement-opted-out"
                    />
                    <StatTile
                        label="On the suppression list"
                        value={counterText(counters?.suppressed, countersLoading)}
                        help="Addresses that no message sends to."
                        data-attr="messaging-hub-engagement-suppressed"
                    />
                </div>
            </div>
            <div className="flex flex-col gap-2">
                <h3 className="m-0 text-sm font-semibold">Transactional emails</h3>
                {templateStats?.status === 'ready' && templateStats.clamped && (
                    <span className="text-xs text-secondary">
                        The send log keeps 30 days, so this shows the last 30 days.
                    </span>
                )}
                {templateStats?.status === 'forbidden' ? (
                    <span className="text-sm text-secondary">
                        You need access to people to see transactional email stats.
                    </span>
                ) : templateStats?.status === 'error' ? (
                    <span className="text-sm text-secondary">Couldn't load transactional email stats.</span>
                ) : (
                    <LemonTable<TransactionalEmailStatsRowApi>
                        data-attr="messaging-hub-engagement-templates"
                        dataSource={templateStats?.status === 'ready' ? templateStats.rows : []}
                        columns={STATS_COLUMNS}
                        rowKey="key"
                        loading={templateStatsLoading}
                        emptyState="No transactional emails sent in this range."
                    />
                )}
            </div>
        </div>
    )
}
