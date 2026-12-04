// PROTOTYPE (throwaway): Variant A's message performance table, one tab per status.
import { useState } from 'react'

import { IconCopy } from '@posthog/icons'
import { LemonButton, LemonTable, LemonTabs } from '@posthog/lemon-ui'

import {
    GROUPS,
    Message,
    MessageGroup,
    TIMEFRAME_LABEL,
    formatNumber,
    liftX,
    messageStats,
    pct,
} from '../prototypeData'
import { Delta } from '../shared/Delta'
import { ChannelIcon, MessageTags } from '../shared/MessageTags'
import { usePrototypeState } from '../shared/PrototypeState'

export function MessagesTable(): JSX.Element {
    const { visible, timeframe, goal, select, createSimilar } = usePrototypeState()
    const [tab, setTab] = useState<MessageGroup>('attention')
    const rows = visible
        .filter((m) => m.group === tab)
        .map((message) => ({ message, stats: messageStats(message, timeframe, goal) }))
    type Row = (typeof rows)[number]

    return (
        <section className="flex flex-col gap-2" data-attr="messaging-messages-table">
            <div>
                <h3 className="m-0 text-base font-semibold">Messages</h3>
                <p className="m-0 text-xs text-secondary">
                    Each email and push, with stats for the {TIMEFRAME_LABEL[timeframe]} against the period before.
                    Click one to see the preview, funnel and replays.
                </p>
            </div>
            <LemonTabs<MessageGroup>
                activeKey={tab}
                onChange={setTab}
                tabs={GROUPS.map((g) => ({
                    key: g.value,
                    label: (
                        <span>
                            {g.label}{' '}
                            <span className="text-tertiary">{visible.filter((m) => m.group === g.value).length}</span>
                        </span>
                    ),
                }))}
            />
            <LemonTable<Row>
                dataSource={rows}
                rowKey={(r) => r.message.id}
                onRow={(r) => ({ onClick: () => select(r.message.id), className: 'cursor-pointer' })}
                emptyState="No messages here for these filters."
                columns={[
                    {
                        title: 'Message',
                        key: 'message',
                        render: (_, { message }: { message: Message }) => (
                            <div className="flex items-start gap-2 py-1">
                                <ChannelIcon message={message} className="mt-0.5 shrink-0 text-lg text-secondary" />
                                <div className="min-w-0">
                                    <div className="font-semibold">{message.name}</div>
                                    <div className="mb-1 text-xs text-tertiary">{message.sourceName}</div>
                                    <MessageTags message={message} />
                                </div>
                            </div>
                        ),
                    },
                    {
                        title: 'Sent',
                        key: 'sent',
                        align: 'right',
                        tooltip:
                            'Emails that left PostHog, or pushes Apple and Google accepted. Change is against the period before.',
                        render: (_, { stats }) => (
                            <div className="flex flex-col items-end">
                                <span className="font-semibold tabular-nums">{formatNumber(stats.sent)}</span>
                                <Delta current={stats.sent} previous={stats.prevSent} />
                            </div>
                        ),
                    },
                    {
                        title: 'Bounce / no device',
                        key: 'bounce',
                        align: 'right',
                        tooltip: 'Emails the inbox refused, or pushes with no registered phone.',
                        render: (_, { message, stats }) =>
                            stats.sent ? (
                                <span
                                    className={`tabular-nums ${message.anomaly?.kind === 'bounce_spike' || message.anomaly?.kind === 'no_device_jump' ? 'font-semibold text-danger' : ''}`}
                                >
                                    {message.channel === 'push'
                                        ? pct(stats.noDevice / stats.sent, 0)
                                        : pct(stats.bounceRate)}
                                </span>
                            ) : (
                                '–'
                            ),
                    },
                    {
                        title: 'Open / tap',
                        key: 'open',
                        align: 'right',
                        tooltip: 'Share of delivered emails opened, or of sent pushes tapped.',
                        render: (_, { stats }) =>
                            stats.sent ? <span className="tabular-nums">{pct(stats.openRate, 0)}</span> : '–',
                    },
                    {
                        title: 'Click',
                        key: 'click',
                        align: 'right',
                        tooltip: 'Share of delivered messages with a link click or tap.',
                        render: (_, { message, stats }) =>
                            stats.sent ? (
                                <span
                                    className={`tabular-nums ${message.anomaly?.kind === 'click_drop' ? 'font-semibold text-danger' : ''}`}
                                >
                                    {pct(stats.clickRate)}
                                </span>
                            ) : (
                                '–'
                            ),
                    },
                    {
                        title: `Conversion`,
                        key: 'conversion',
                        align: 'right',
                        tooltip: `Share of delivered that did ${goal} within 7 days of a click, and how much more often clickers did it than people who didn’t click.`,
                        render: (_, { stats }) =>
                            stats.sent ? (
                                <div className="flex flex-col items-end gap-0.5">
                                    <span className="font-semibold tabular-nums">{pct(stats.conversionRate)}</span>
                                    <span className="rounded bg-success-highlight px-1 text-[11px] font-semibold text-success">
                                        {liftX(stats.convClicked, stats.convNoClick)} lift
                                    </span>
                                </div>
                            ) : (
                                '–'
                            ),
                    },
                    {
                        key: 'actions',
                        width: 0,
                        render: (_, { message }) => (
                            <LemonButton
                                size="xsmall"
                                type="secondary"
                                icon={<IconCopy />}
                                onClick={(event) => {
                                    event.stopPropagation()
                                    createSimilar(message)
                                }}
                            >
                                Create similar
                            </LemonButton>
                        ),
                    },
                ]}
            />
        </section>
    )
}
