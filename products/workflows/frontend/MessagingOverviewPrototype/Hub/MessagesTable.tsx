// PROTOTYPE (throwaway): every message with its stats and micro-charts for the timeframe. "Open" opens the Peek.
import { useState } from 'react'

import { LemonButton, LemonTable, LemonTabs } from '@posthog/lemon-ui'

import { GROUPS, Message, MessageGroup, STATUS_LABEL, formatNumber, liftX, messageStats, pct } from '../prototypeData'
import { Delta } from '../shared/Delta'
import { MessageBadges, TypeIcon } from '../shared/MessageBadges'
import { usePrototypeState } from '../shared/PrototypeState'
import { ComboTrend, MiniFunnel, RateLine, SendBars, rateSeries } from './RowGraphs'

export type HubLook = 'editorial' | 'signals'
type Tab = 'all' | MessageGroup

export function MessagesTable({ look }: { look: HubLook }): JSX.Element {
    const { visible, timeframe, goal, window, openPeek } = usePrototypeState()
    const [tab, setTab] = useState<Tab>('all')
    const rows = visible
        .filter((m) => tab === 'all' || m.group === tab)
        .map((message) => ({ message, stats: messageStats(message, timeframe, goal, window) }))
    type Row = (typeof rows)[number]

    const messageColumn = {
        title: 'Message',
        key: 'message',
        render: (_: unknown, { message }: { message: Message }) => (
            <div className="flex items-start gap-2.5 py-1.5">
                <TypeIcon message={message} />
                <div className="min-w-0">
                    <div className="font-semibold">{message.name}</div>
                    <div className="mb-1 text-xs text-tertiary">
                        {STATUS_LABEL[message.group]} · {message.sourceName}
                    </div>
                    <MessageBadges message={message} />
                </div>
            </div>
        ),
    }
    const openColumn = {
        key: 'open',
        width: 0,
        render: (_: unknown, { message }: { message: Message }) => (
            <LemonButton
                size="small"
                type="secondary"
                onClick={(event) => {
                    event.stopPropagation()
                    openPeek(message.id)
                }}
                data-attr="messaging-row-open"
            >
                Open
            </LemonButton>
        ),
    }
    const noSends = <span className="text-tertiary">–</span>

    const editorialColumns = [
        messageColumn,
        {
            title: 'Sent',
            key: 'sent',
            tooltip:
                'Emails that left PostHog, or pushes Apple and Google accepted. Bars show each day or hour; red marks an anomaly.',
            render: (_: unknown, { stats }: Row) =>
                stats.sent ? (
                    <div className="flex flex-col gap-1">
                        <span className="flex items-baseline gap-1.5">
                            <span className="font-semibold tabular-nums">{formatNumber(stats.sent)}</span>
                            <Delta current={stats.sent} previous={stats.prevSent} />
                        </span>
                        <SendBars series={stats.series} />
                    </div>
                ) : (
                    noSends
                ),
        },
        {
            title: 'Bounce / no device',
            key: 'bounce',
            tooltip: 'Emails the inbox refused, or pushes to people with no registered phone.',
            render: (_: unknown, { message, stats }: Row) =>
                stats.sent ? (
                    <div className="flex flex-col gap-1">
                        <span
                            className={`font-semibold tabular-nums ${message.anomaly?.kind === 'bounce_spike' || message.anomaly?.kind === 'no_device_jump' ? 'text-danger' : ''}`}
                        >
                            {message.channel === 'push' ? pct(stats.noDevice / stats.sent, 0) : pct(stats.bounceRate)}
                        </span>
                        <RateLine
                            values={
                                message.channel === 'push'
                                    ? stats.series.map((p) => (p.sent ? (message.noDeviceRate ?? 0) : null))
                                    : rateSeries(stats.series, 'sent', 'delivered').map((v) =>
                                          v === null ? null : 1 - v
                                      )
                            }
                            flagged={stats.series.map((p) => !!p.anomaly)}
                            color="#64748b"
                        />
                    </div>
                ) : (
                    noSends
                ),
        },
        {
            title: 'Open / tap',
            key: 'open-rate',
            tooltip: 'Share of delivered emails opened, or of sent pushes tapped.',
            render: (_: unknown, { stats }: Row) =>
                stats.sent ? (
                    <div className="flex flex-col gap-1">
                        <span className="font-semibold tabular-nums">{pct(stats.openRate, 0)}</span>
                        <RateLine
                            values={rateSeries(stats.series, 'delivered', 'opened')}
                            flagged={stats.series.map(() => false)}
                            color="#8b5cf6"
                        />
                    </div>
                ) : (
                    noSends
                ),
        },
        {
            title: 'Click',
            key: 'click',
            tooltip: 'Share of delivered messages with a link click or tap.',
            render: (_: unknown, { message, stats }: Row) =>
                stats.sent ? (
                    <div className="flex flex-col gap-1">
                        <span
                            className={`font-semibold tabular-nums ${message.anomaly?.kind === 'click_drop' ? 'text-danger' : ''}`}
                        >
                            {pct(stats.clickRate)}
                        </span>
                        <RateLine
                            values={rateSeries(stats.series, 'delivered', 'clicked')}
                            flagged={stats.series.map((p) => !!p.anomaly && message.anomaly?.kind === 'click_drop')}
                            color="#f59e0b"
                        />
                    </div>
                ) : (
                    noSends
                ),
        },
        {
            title: 'Conversion',
            key: 'conversion',
            align: 'right' as const,
            tooltip: `Share of delivered that did ${goal} within ${window} days of a click, and how much more often clickers did it than people who didn’t click.`,
            render: (_: unknown, { stats }: Row) =>
                stats.sent ? (
                    <div className="flex flex-col items-end gap-0.5">
                        <span className="font-semibold tabular-nums">{pct(stats.conversionRate)}</span>
                        <span className="rounded bg-success-highlight px-1 text-[11px] font-semibold text-success">
                            {liftX(stats.convClicked, stats.convNoClick)} lift
                        </span>
                    </div>
                ) : (
                    noSends
                ),
        },
        openColumn,
    ]

    const signalColumns = [
        messageColumn,
        {
            title: 'Funnel',
            key: 'funnel',
            tooltip: 'Sent, delivered, opened, clicked and converted. Each number is the share of the step before.',
            render: (_: unknown, { stats }: Row) => (stats.sent ? <MiniFunnel stats={stats} /> : noSends),
        },
        {
            title: 'Trend',
            key: 'trend',
            tooltip: 'Grey bars are sends, the amber line is the click rate. Red marks an anomaly.',
            render: (_: unknown, { stats }: Row) =>
                stats.sent ? (
                    <div className="flex flex-col gap-0.5">
                        <ComboTrend series={stats.series} />
                        <span className="text-[11px] text-tertiary">
                            {formatNumber(stats.sent)} sent <Delta current={stats.sent} previous={stats.prevSent} />
                        </span>
                    </div>
                ) : (
                    noSends
                ),
        },
        {
            title: 'Activation lift',
            key: 'lift',
            align: 'right' as const,
            tooltip: `How much more often people who clicked did ${goal} than people who didn’t, and the share of delivered that converted.`,
            render: (_: unknown, { stats }: Row) =>
                stats.sent ? (
                    <div className="flex flex-col items-end">
                        <span className="text-xl font-bold tabular-nums text-success">
                            {liftX(stats.convClicked, stats.convNoClick)}
                        </span>
                        <span className="text-[11px] text-tertiary tabular-nums">
                            {pct(stats.conversionRate)} converted
                        </span>
                    </div>
                ) : (
                    noSends
                ),
        },
        openColumn,
    ]

    return (
        <section className="flex flex-col gap-2" data-attr="messaging-messages-table">
            <LemonTabs<Tab>
                activeKey={tab}
                onChange={setTab}
                tabs={[
                    {
                        key: 'all' as Tab,
                        label: (
                            <span>
                                All <span className="text-tertiary">{visible.length}</span>
                            </span>
                        ),
                    },
                    ...GROUPS.map((g) => ({
                        key: g.value as Tab,
                        label: (
                            <span>
                                {g.label}{' '}
                                <span className="text-tertiary">
                                    {visible.filter((m) => m.group === g.value).length}
                                </span>
                            </span>
                        ),
                    })),
                ]}
            />
            <LemonTable<Row>
                dataSource={rows}
                rowKey={(r) => r.message.id}
                onRow={(r) => ({ onClick: () => openPeek(r.message.id), className: 'cursor-pointer' })}
                emptyState="No messages here. Change the message filter or pick another tab."
                columns={look === 'editorial' ? editorialColumns : signalColumns}
            />
        </section>
    )
}
