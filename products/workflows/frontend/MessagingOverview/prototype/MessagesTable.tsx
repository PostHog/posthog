// PROTOTYPE (throwaway): the unified Messages table. A facet search bar (`tag:`, `owner:`, `type:`, `status:`,
// `channel:`, `-` to negate, bare words to search) and saved views filter every message of the range in the
// browser, so the URL keeps a short query instead of message ids. A full row click opens the message, the leading
// icon glows when it needs attention, and the Tags column edits real tags in place.
import clsx from 'clsx'
import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconChevronRight, IconX } from '@posthog/icons'
import { LemonButton, LemonSegmentedButton, LemonTable, LemonTableColumns, Tooltip } from '@posthog/lemon-ui'
import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { MessagingMessageApi, MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { WorkflowTagsCell } from '../../Workflows/WorkflowTagsCell'
import { MessagingDelta } from '../MessagingDelta'
import {
    ATTENTION_REASON_LABELS,
    KIND_LABELS,
    bounceRate,
    clickRate,
    messageStatusLabels,
    noDeviceRate,
    openRate,
    perSendSeries,
    sentCount,
} from '../messagingMetrics'
import {
    MESSAGING_DATE_RANGES,
    MESSAGING_PAGE_SIZE,
    MessagingDateRange,
    messagingOverviewLogic,
} from '../messagingOverviewLogic'
import {
    FacetDefinition,
    FacetFilter,
    FacetSearchValue,
    createFacetMatcher,
    facetFilterKey,
} from './FacetSearchBar/facetQuery'
import { FacetSearchBar } from './FacetSearchBar/FacetSearchBar'
import { TargetLink, clickRowLink, targetForMessage } from './OpenMessage'
import { PrototypeKindIcon } from './PrototypeKindIcon'
import { STATUS_LABELS, messageStatuses, usePrototypeMessages } from './prototypeMessages'
import { PrototypeOwner, PrototypeTags, usePrototypeTags } from './prototypeTags'
import { PrototypeSavedViewTabs } from './savedViews/PrototypeSavedViewTabs'
import { PrototypeSavedView, usePrototypeSavedViews } from './savedViews/usePrototypeSavedViews'

interface MessageRow extends MessagingMessageApi {
    tags: string[]
    owner: PrototypeOwner | null
    statuses: string[]
}

const TYPE_LABELS: Record<string, string> = {
    workflow: 'Workflow',
    broadcast: 'Broadcast',
    transactional: 'Transactional',
}

const MESSAGE_FACETS: FacetDefinition<MessageRow>[] = [
    {
        key: 'status',
        label: 'Status',
        description: 'Live, needs attention, scheduled, paused, draft or failed',
        getValues: (row) => row.statuses,
        formatValue: (value) => STATUS_LABELS[value.toLowerCase()] ?? value,
        normalizeValue: (value) => value.toLowerCase().replace(/\s+/g, '_'),
        showOnFocus: true,
    },
    {
        key: 'type',
        aliases: ['kind'],
        label: 'Type',
        description: 'Workflow, broadcast or transactional',
        getValues: (row) => [row.kind],
        formatValue: (value) => TYPE_LABELS[value.toLowerCase()] ?? value,
        normalizeValue: (value) => value.toLowerCase(),
        showOnFocus: true,
    },
    {
        key: 'tag',
        aliases: ['tags'],
        label: 'Tag',
        description: 'Tags on the message',
        getValues: (row) => row.tags,
        emptyLabel: 'No message has a tag yet',
        showOnFocus: true,
    },
    {
        key: 'owner',
        aliases: ['createdBy', 'author'],
        label: 'Owner',
        description: 'Who created the message',
        getValues: (row) => (row.owner ? [row.owner.name] : []),
        freeTextValues: true,
        showOnFocus: true,
    },
    {
        key: 'channel',
        label: 'Channel',
        description: 'Email or push',
        getValues: (row) => row.channels,
        formatValue: (value) => (value.toLowerCase() === 'push' ? 'Push' : 'Email'),
        normalizeValue: (value) => value.toLowerCase(),
    },
]

const matchesText = (row: MessageRow, text: string): boolean => row.name.toLowerCase().includes(text.toLowerCase())

const builtIn = (id: string, name: string, filters: FacetFilter[] = []): PrototypeSavedView => ({
    id,
    name,
    value: { filters, text: '' },
    builtIn: true,
})
const status = (value: string): FacetFilter[] => [{ facet: 'status', value, negated: false }]

const BUILT_IN_VIEWS: PrototypeSavedView[] = [
    builtIn('all', 'All'),
    builtIn('needs-attention', 'Needs attention', status('needs_attention')),
    builtIn('live', 'Live', status('live')),
    builtIn('scheduled', 'Scheduled', status('scheduled')),
    builtIn('paused', 'Paused', status('paused')),
    builtIn('drafts', 'Drafts', status('draft')),
]

function rateText(rate: number | null): string | null {
    return rate === null ? null : percentage(rate, 1)
}

/** A rate's trend per send. A one-off send (a broadcast) has a single bucket with sends, so it shows the count per
 * bucket as bars instead, which reads as "when it went out" rather than no trend at all. */
function MetricCell({
    value,
    rate,
    counts,
    extra,
    dataAttr,
}: {
    value: string | null
    rate: number[] | null
    counts: number[] | null
    extra?: JSX.Element | null
    dataAttr: string
}): JSX.Element {
    const theme = useChartTheme()
    if (value === null) {
        return <span className="text-tertiary">-</span>
    }
    const asLine = !!rate && rate.length > 1
    const bars = !asLine && counts && counts.some((count) => count > 0) ? counts : null
    return (
        <div className="flex flex-col gap-1" data-attr={dataAttr}>
            <span className="flex items-baseline gap-1.5">
                <span className="font-semibold tabular-nums">{value}</span>
                {extra}
            </span>
            {(asLine || bars) && (
                <div className="w-24" aria-hidden data-attr="prototype-sparkline">
                    <Sparkline
                        data={asLine ? rate! : bars!}
                        type={asLine ? 'line' : 'bar'}
                        theme={theme}
                        color={theme.colors[0]}
                        height={20}
                        valueDomain={{ include: [0] }}
                    />
                </div>
            )}
        </div>
    )
}

function attentionTone(message: MessagingMessageApi): 'danger' | 'warning' | null {
    if (message.broadcast_state === 'failed') {
        return 'danger'
    }
    return message.needs_attention ? 'warning' : null
}

function columns(tags: PrototypeTags, onTagClick: (tag: string) => void): LemonTableColumns<MessageRow> {
    return [
        {
            title: 'Message',
            key: 'message',
            render: (_, message) => {
                const tone = attentionTone(message)
                const status = messageStatusLabels(message)
                const reasons = message.attention_reasons.map((reason) => ATTENTION_REASON_LABELS[reason]).join(' ')
                return (
                    <div className="flex min-w-0 items-center gap-2.5 py-1">
                        <PrototypeKindIcon
                            kind={message.kind}
                            isCodeSend={message.is_code_send}
                            tone={tone}
                            reason={tone === 'danger' && !reasons ? 'The broadcast failed to send.' : reasons}
                        />
                        <div className="flex min-w-0 max-w-[18rem] flex-col @min-[80rem]/main-content:max-w-[30rem]">
                            <TargetLink
                                target={targetForMessage(message)}
                                className="truncate font-semibold text-primary hover:underline"
                            >
                                <span data-attr="messaging-overview-message-name" title={message.name}>
                                    {message.name}
                                </span>
                            </TargetLink>
                            <span className="truncate text-xs text-tertiary">
                                {[
                                    message.is_code_send ? 'Sent from code' : KIND_LABELS[message.kind],
                                    ...status,
                                    message.channels.map((c) => (c === 'push' ? 'Push' : 'Email')).join(' + '),
                                ]
                                    .filter(Boolean)
                                    .join(' · ')}
                            </span>
                        </div>
                    </div>
                )
            },
        },
        {
            title: 'Sent',
            key: 'sent',
            tooltip: 'Emails and push notifications sent, against the period before.',
            render: (_, message) => (
                <MetricCell
                    value={humanFriendlyNumber(sentCount(message.counts))}
                    rate={message.sent_series && message.sent_series.length > 1 ? message.sent_series : null}
                    counts={message.sent_series}
                    extra={<MessagingDelta deltaPct={message.sent_delta_pct} />}
                    dataAttr="prototype-cell-sent"
                />
            ),
        },
        {
            title: 'Bounce',
            key: 'bounce',
            tooltip: 'Emails that bounced, per email sent. For push only messages, sends with no eligible device.',
            render: (_, message) => {
                const pushOnly = !message.channels.includes('email')
                return (
                    <MetricCell
                        value={rateText(pushOnly ? noDeviceRate(message.counts) : bounceRate(message.counts))}
                        rate={pushOnly ? null : perSendSeries(message.bounce_series, message.sent_series)}
                        counts={pushOnly ? null : message.bounce_series}
                        extra={pushOnly ? <span className="text-xs text-tertiary">No eligible device</span> : null}
                        dataAttr="prototype-cell-bounce"
                    />
                )
            },
        },
        {
            title: 'Open rate',
            key: 'open',
            tooltip: 'Email opens per email delivered, plus push opens per push sent.',
            render: (_, message) => (
                <MetricCell
                    value={rateText(openRate(message.counts))}
                    rate={perSendSeries(message.open_series, message.sent_series)}
                    counts={message.open_series}
                    dataAttr="prototype-cell-open"
                />
            ),
        },
        {
            title: 'Click rate',
            key: 'click',
            tooltip: 'Email link clicks per email delivered.',
            render: (_, message) => (
                <MetricCell
                    value={rateText(clickRate(message.counts))}
                    rate={perSendSeries(message.click_series, message.sent_series)}
                    counts={message.click_series}
                    dataAttr="prototype-cell-click"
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
            title: 'Owner',
            key: 'owner',
            render: (_, row) =>
                row.owner ? (
                    <Tooltip title={row.owner.sample ? 'Sample owner for the prototype' : row.owner.email}>
                        <span className="flex items-center gap-1.5 whitespace-nowrap" data-attr="prototype-owner-cell">
                            <ProfilePicture
                                user={
                                    row.owner.sample
                                        ? { first_name: row.owner.name }
                                        : { first_name: row.owner.name, email: row.owner.email }
                                }
                                size="sm"
                            />
                            <span className="max-w-32 truncate text-secondary">{row.owner.name}</span>
                        </span>
                    </Tooltip>
                ) : (
                    <span className="text-tertiary">-</span>
                ),
        },
        {
            title: 'Tags',
            key: 'tags',
            render: (_, message) => (
                // The tag editor lives inside a clickable row, so its clicks must not open the message.
                <div
                    className="click-outside-block min-w-28"
                    onClick={(event) => event.stopPropagation()}
                    data-attr="prototype-tags-cell"
                >
                    {tags.tagsById === null ? (
                        <span className="text-xs text-tertiary">…</span>
                    ) : (
                        <WorkflowTagsCell
                            tags={tags.tagsById[message.workflow_id] ?? []}
                            canEdit
                            onChange={(next) => tags.setTags(message.workflow_id, next)}
                            onTagClick={onTagClick}
                        />
                    )}
                </div>
            ),
        },
        {
            key: 'chevron',
            width: 0,
            render: () => (
                <IconChevronRight className="text-lg text-tertiary opacity-0 transition-all group-hover:translate-x-0.5 group-hover:opacity-100" />
            ),
        },
    ]
}

export function MessagesTable({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { params: overviewParams } = useValues(messagingOverviewLogic)
    const { setDateRange } = useActions(messagingOverviewLogic)
    const { messages, failed } = usePrototypeMessages(overviewParams.dateRange)
    const tags = usePrototypeTags()
    const saved = usePrototypeSavedViews({
        storageKey: 'messages',
        builtIns: BUILT_IN_VIEWS,
        facets: MESSAGE_FACETS,
        queryParam: 'mq',
        textParam: 'ms',
        viewParam: 'mview',
    })

    const rows: MessageRow[] = useMemo(
        () =>
            (messages ?? overview.messages).map((message) => ({
                ...message,
                tags: tags.tagsById?.[message.workflow_id] ?? [],
                owner: tags.ownersById[message.workflow_id] ?? null,
                statuses: messageStatuses(message),
            })),
        [messages, overview.messages, tags.tagsById, tags.ownersById]
    )

    const shown = useMemo(
        () => rows.filter(createFacetMatcher(saved.value, MESSAGE_FACETS, matchesText)),
        [rows, saved.value]
    )
    const viewCounts = useMemo(() => {
        const counts: Record<string, number> = {}
        for (const view of saved.views) {
            counts[view.id] = rows.filter(createFacetMatcher(view.value, MESSAGE_FACETS, matchesText)).length
        }
        return counts
    }, [rows, saved.views])

    const addTagFilter = (tag: string): void => {
        const filter = { facet: 'tag', value: tag, negated: false }
        if (!saved.value.filters.some((f) => facetFilterKey(f) === facetFilterKey(filter))) {
            saved.setValue({ ...saved.value, filters: [...saved.value.filters, filter] })
        }
    }
    const setValue = (value: FacetSearchValue): void => saved.setValue(value)

    return (
        <section className="flex min-w-0 flex-col gap-2" data-attr="prototype-messages">
            <div className="flex flex-wrap items-center gap-2">
                <div className="min-w-80 flex-1" data-attr="prototype-messages-search">
                    <FacetSearchBar<MessageRow>
                        facets={MESSAGE_FACETS}
                        items={rows}
                        value={saved.value}
                        onChange={setValue}
                        matchesText={matchesText}
                        placeholder="Search messages, or filter by status:, type:, tag:, owner:, channel:"
                        dataAttr="prototype-messages-facets"
                    />
                </div>
                <LemonSegmentedButton<MessagingDateRange>
                    size="small"
                    value={overviewParams.dateRange}
                    onChange={setDateRange}
                    options={MESSAGING_DATE_RANGES.map((range) => ({ value: range, label: range }))}
                />
            </div>
            <PrototypeSavedViewTabs saved={saved} viewCounts={viewCounts} dataAttr="prototype-messages-views" />
            <LemonTable<MessageRow>
                data-attr="messaging-overview-table"
                dataSource={shown}
                columns={columns(tags, addTagFilter)}
                rowKey="workflow_id"
                loading={messages === null && !failed}
                rowClassName={(message) => {
                    const tone = attentionTone(message)
                    return clsx(
                        'group cursor-pointer transition-colors',
                        tone === 'danger' && 'bg-danger-highlight/60',
                        tone === 'warning' && 'bg-warning-highlight/50'
                    )
                }}
                onRow={() => ({ onClick: clickRowLink })}
                emptyState={
                    <div className="flex flex-col items-center gap-2 py-4">
                        <span>No messages match these filters.</span>
                        <LemonButton
                            size="small"
                            type="secondary"
                            icon={<IconX />}
                            onClick={() => saved.applyView(BUILT_IN_VIEWS[0])}
                        >
                            Clear filters
                        </LemonButton>
                    </div>
                }
                pagination={{ pageSize: MESSAGING_PAGE_SIZE }}
            />
        </section>
    )
}
