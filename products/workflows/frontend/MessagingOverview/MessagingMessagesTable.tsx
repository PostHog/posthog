import { useActions, useValues } from 'kea'

import { LemonButton, LemonTable, LemonTableColumns, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { LemonTabs } from 'lib/lemon-ui/LemonTabs'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { MessagingMessageApi, MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingDelta } from './MessagingDelta'
import { MessagingKindIcon } from './MessagingKindIcon'
import { MessagingMetricCell } from './MessagingMetricCell'
import {
    ATTENTION_REASON_LABELS,
    messageStatusLabels,
    KIND_LABELS,
    bounceRate,
    clickRate,
    noDeviceRate,
    openRate,
    perSendSeries,
    sentCount,
} from './messagingMetrics'
import { MESSAGING_PAGE_SIZE, MessagingTab, messagingOverviewLogic } from './messagingOverviewLogic'
import { messagingPeekLogic } from './messagingPeekLogic'

const TABS: { key: MessagingTab; label: string }[] = [
    { key: 'all', label: 'All' },
    { key: 'needs_attention', label: 'Needs attention' },
    { key: 'live', label: 'Live' },
    { key: 'scheduled', label: 'Scheduled' },
    { key: 'paused', label: 'Paused' },
    { key: 'drafts', label: 'Drafts' },
]

function rateText(rate: number | null): string | null {
    return rate === null ? null : percentage(rate, 1)
}

function MessagingOpenButton({ message }: { message: MessagingMessageApi }): JSX.Element {
    const { openPeek } = useActions(messagingPeekLogic)
    return (
        <LemonButton
            size="small"
            type="secondary"
            onClick={() => openPeek(message)}
            data-attr="messaging-overview-row-open"
        >
            Open
        </LemonButton>
    )
}

const COLUMNS: LemonTableColumns<MessagingMessageApi> = [
    {
        title: 'Message',
        key: 'message',
        render: (_, message) => (
            <div className="flex min-w-0 items-start gap-2 py-1">
                <MessagingKindIcon kind={message.kind} isCodeSend={message.is_code_send} />
                <div className="flex min-w-0 flex-col gap-1">
                    <span className="font-semibold" data-attr="messaging-overview-message-name">
                        {message.name}
                    </span>
                    <div className="flex flex-wrap items-center gap-1">
                        <LemonTag size="small">{KIND_LABELS[message.kind]}</LemonTag>
                        {messageStatusLabels(message).map((label) => (
                            <LemonTag key={label} size="small" type="muted">
                                {label}
                            </LemonTag>
                        ))}
                        {message.is_code_send && (
                            <LemonTag size="small" type="highlight">
                                Code send
                            </LemonTag>
                        )}
                        {message.channels.map((channel) => (
                            <LemonTag key={channel} size="small" type="muted">
                                {channel === 'push' ? 'Push' : 'Email'}
                            </LemonTag>
                        ))}
                        {message.needs_attention && (
                            <Tooltip
                                title={message.attention_reasons
                                    .map((reason) => ATTENTION_REASON_LABELS[reason])
                                    .join(' ')}
                            >
                                <LemonTag size="small" type="warning">
                                    Needs attention
                                </LemonTag>
                            </Tooltip>
                        )}
                    </div>
                </div>
            </div>
        ),
    },
    {
        title: 'Sent',
        key: 'sent',
        tooltip: 'Emails and push notifications sent, against the period before.',
        render: (_, message) => (
            <MessagingMetricCell
                value={humanFriendlyNumber(sentCount(message.counts))}
                series={message.sent_series}
                extra={<MessagingDelta deltaPct={message.sent_delta_pct} />}
            />
        ),
    },
    {
        title: 'Bounce',
        key: 'bounce',
        tooltip:
            'Emails that bounced, per email sent. For push only messages, sends with no eligible device. The trend line shows bounces per send.',
        render: (_, message) => {
            const pushOnly = !message.channels.includes('email')
            return (
                <MessagingMetricCell
                    value={rateText(pushOnly ? noDeviceRate(message.counts) : bounceRate(message.counts))}
                    series={pushOnly ? null : perSendSeries(message.bounce_series, message.sent_series)}
                    extra={pushOnly ? <span className="text-xs text-tertiary">No eligible device</span> : null}
                />
            )
        },
    },
    {
        title: 'Open rate',
        key: 'open',
        tooltip: 'Email opens per email delivered, plus push opens per push sent. The trend line shows opens per send.',
        render: (_, message) => (
            <MessagingMetricCell
                value={rateText(openRate(message.counts))}
                series={perSendSeries(message.open_series, message.sent_series)}
            />
        ),
    },
    {
        title: 'Click rate',
        key: 'click',
        tooltip: 'Email link clicks per email delivered. The trend line shows clicks per send.',
        render: (_, message) => (
            <MessagingMetricCell
                value={rateText(clickRate(message.counts))}
                series={perSendSeries(message.click_series, message.sent_series)}
            />
        ),
    },
    {
        title: 'Conversions',
        key: 'conversions',
        align: 'right',
        tooltip: "Runs that reached the workflow's goal.",
        render: (_, message) => (
            <span className="font-semibold tabular-nums">
                {humanFriendlyNumber(message.counts.workflow_conversions)}
            </span>
        ),
    },
    {
        key: 'actions',
        width: 0,
        render: (_, message) => <MessagingOpenButton message={message} />,
    },
]

export function MessagingMessagesTable({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { params, overviewLoading } = useValues(messagingOverviewLogic)
    const { setTab, setPage } = useActions(messagingOverviewLogic)
    const pageCount = Math.max(1, Math.ceil(overview.count / MESSAGING_PAGE_SIZE))

    return (
        <section className="flex flex-col gap-2">
            <LemonTabs<MessagingTab>
                activeKey={params.tab}
                onChange={setTab}
                data-attr="messaging-overview-tabs"
                tabs={TABS.map((tab) => ({
                    key: tab.key,
                    label: <span>{`${tab.label} ${overview.tab_counts[tab.key] ?? 0}`}</span>,
                }))}
            />
            <LemonTable<MessagingMessageApi>
                data-attr="messaging-overview-table"
                dataSource={overview.messages}
                columns={COLUMNS}
                rowKey="workflow_id"
                loading={overviewLoading}
                emptyState="No messages in this tab. Pick another tab or change the message filter."
                pagination={{
                    controlled: true,
                    pageSize: MESSAGING_PAGE_SIZE,
                    currentPage: params.page,
                    // The overview logic writes the page to the URL, so the pager must not push a second entry.
                    useUrl: false,
                    entryCount: overview.count,
                    onForward: params.page < pageCount ? () => setPage(params.page + 1) : undefined,
                    onBackward: params.page > 1 ? () => setPage(params.page - 1) : undefined,
                }}
            />
        </section>
    )
}
