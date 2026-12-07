import clsx from 'clsx'
import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconChevronRight } from '@posthog/icons'
import { LemonSkeleton, LemonTable, LemonTableColumns } from '@posthog/lemon-ui'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import type { MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { WorkflowTagsCell } from '../../../Workflows/WorkflowTagsCell'
import { peekForMessage } from '../../drawer/messagingDrawerLogic'
import { PeekLink } from '../../drawer/PeekLink'
import { clickRowLink } from '../../drawer/rowLink'
import { MAX_OFFSET, MESSAGES_PAGE_SIZE, canPageForward } from '../../hubUrl'
import { MessagingDelta } from '../../MessagingDelta'
import { MessagingKindIcon } from '../../MessagingKindIcon'
import {
    KIND_LABELS,
    attentionText,
    bounceRate,
    clickRate,
    messageStatusLabels,
    messageTone,
    noDeviceRate,
    openRate,
    sentCount,
} from '../../messagingMetrics'
import { messagingOverviewLogic } from '../../messagingOverviewLogic'
import { OverviewLoadError } from '../../OverviewLoadError'
import { addFacetFilter, serializeFacetQuery } from '../../search/facetQuery'
import { MESSAGE_FACETS, messageFacetsWithValues } from '../../search/facets'
import { FacetSearchBar } from '../../search/FacetSearchBar'
import { BuiltInView, SavedViewTabs } from '../../search/SavedViewTabs'
import { MessageMetricCell } from './MessageMetricCell'
import { MessageOwner } from './MessageOwner'

const BUILT_IN_VIEWS: { id: string; name: string }[] = [
    { id: 'all', name: 'All' },
    { id: 'needs_attention', name: 'Needs attention' },
    { id: 'live', name: 'Live' },
    { id: 'scheduled', name: 'Scheduled' },
    { id: 'paused', name: 'Paused' },
    { id: 'drafts', name: 'Drafts' },
]

function isOneOff(message: MessagingMessageApi): boolean {
    return (message.sent_series ?? []).filter((count) => count > 0).length <= 1
}

function rateText(rate: number | null): string | null {
    return rate === null ? null : percentage(rate, 1)
}

function MessageCell({ message }: { message: MessagingMessageApi }): JSX.Element {
    const tone = messageTone(message)
    const meta = [
        message.is_code_send ? 'Sent from code' : KIND_LABELS[message.kind],
        ...messageStatusLabels(message),
        message.channels.map((channel) => (channel === 'push' ? 'Push' : 'Email')).join(' and '),
    ].filter(Boolean)
    return (
        <div className="flex min-w-0 items-center gap-2.5 py-1">
            <MessagingKindIcon
                kind={message.kind}
                isCodeSend={message.is_code_send}
                tone={tone}
                reason={
                    attentionText(message.attention_reasons) ||
                    (tone === 'danger' ? 'The broadcast failed to send.' : undefined)
                }
            />
            <div className="flex min-w-0 max-w-[18rem] flex-col @min-[80rem]/main-content:max-w-[30rem]">
                <PeekLink
                    target={peekForMessage(message)}
                    title={message.name}
                    className="min-w-0 font-semibold text-primary hover:underline"
                >
                    <span
                        className="ph-no-capture block truncate"
                        title={message.name}
                        data-attr="messaging-hub-message-name"
                    >
                        {message.name}
                    </span>
                </PeekLink>
                <span className="truncate text-xs text-tertiary">{meta.join(', ')}</span>
            </div>
        </div>
    )
}

export function MessagesSection(): JSX.Element {
    const { hub, messagesQuery, overview, displayedMessages, overviewLoading, overviewLoadFailed } =
        useValues(messagingOverviewLogic)
    const { setMessagesQuery, setMessagesView, setMessagesStart, updateMessageTags } =
        useActions(messagingOverviewLogic)

    const facets = useMemo(
        () => messageFacetsWithValues(overview?.available_tags ?? [], overview?.available_owners ?? []),
        [overview?.available_tags, overview?.available_owners]
    )
    const editDisabled = getAccessControlDisabledReason(AccessControlResourceType.Workflow, AccessControlLevel.Editor)
    const builtIns: BuiltInView[] = BUILT_IN_VIEWS.map((view) => ({ ...view, count: overview?.tab_counts[view.id] }))
    const hasMore = !!overview && hub.messagesStart + MESSAGES_PAGE_SIZE < overview.count
    const pagingCapped = hasMore && !canPageForward(hub.messagesStart, MESSAGES_PAGE_SIZE)

    const addTagFilter = (tag: string): void =>
        setMessagesQuery(
            serializeFacetQuery({
                ...messagesQuery,
                filters: addFacetFilter(
                    messagesQuery.filters,
                    { key: 'tag', value: tag, negated: false },
                    MESSAGE_FACETS
                ),
            })
        )

    const columns: LemonTableColumns<MessagingMessageApi> = [
        { title: 'Message', key: 'message', render: (_, message) => <MessageCell message={message} /> },
        {
            title: 'Sent',
            key: 'sent',
            tooltip:
                'Emails and push notifications sent, against the range before. The trend shows sends over the range.',
            render: (_, message) => (
                <MessageMetricCell
                    value={humanFriendlyNumber(sentCount(message.counts))}
                    counts={message.sent_series}
                    oneOff={isOneOff(message)}
                    extra={<MessagingDelta deltaPct={message.sent_delta_pct} />}
                    data-attr="messaging-hub-cell-sent"
                />
            ),
        },
        {
            title: 'Bounce',
            key: 'bounce',
            tooltip:
                'Emails that bounced, per email sent. For push-only messages, sends with no eligible device. The trend shows bounces over the range.',
            render: (_, message) => {
                const pushOnly = !message.channels.includes('email')
                return (
                    <MessageMetricCell
                        value={rateText(pushOnly ? noDeviceRate(message.counts) : bounceRate(message.counts))}
                        counts={pushOnly ? null : message.bounce_series}
                        oneOff={isOneOff(message)}
                        extra={pushOnly ? <span className="text-xs text-tertiary">No eligible device</span> : null}
                        data-attr="messaging-hub-cell-bounce"
                    />
                )
            },
        },
        {
            title: 'Open rate',
            key: 'open',
            tooltip:
                'Opens per email sent with tracking on, plus push opens per push sent. The trend shows opens over the range.',
            render: (_, message) => (
                <MessageMetricCell
                    value={rateText(openRate(message.counts))}
                    counts={message.open_series}
                    oneOff={isOneOff(message)}
                    data-attr="messaging-hub-cell-open"
                />
            ),
        },
        {
            title: 'Click rate',
            key: 'click',
            tooltip: 'Link clicks per email sent with tracking on. The trend shows clicks over the range.',
            render: (_, message) => (
                <MessageMetricCell
                    value={rateText(clickRate(message.counts))}
                    counts={message.click_series}
                    oneOff={isOneOff(message)}
                    data-attr="messaging-hub-cell-click"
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
        { title: 'Owner', key: 'owner', render: (_, message) => <MessageOwner owner={message.created_by} /> },
        {
            title: 'Tags',
            key: 'tags',
            render: (_, message) => (
                <div className="ph-no-capture click-outside-block min-w-28" data-attr="messaging-hub-tags">
                    <WorkflowTagsCell
                        tags={message.tags}
                        canEdit={!editDisabled}
                        onChange={(tags) => updateMessageTags(message.workflow_id, tags)}
                        onTagClick={addTagFilter}
                    />
                </div>
            ),
        },
        {
            key: 'chevron',
            width: 0,
            render: () => (
                <IconChevronRight className="text-lg text-tertiary opacity-0 transition-all group-hover:translate-x-0.5 group-hover:opacity-100 motion-reduce:transition-none" />
            ),
        },
    ]

    return (
        <section className="flex min-w-0 flex-col gap-2" data-attr="messaging-hub-messages">
            <FacetSearchBar
                facets={facets}
                query={messagesQuery}
                onChange={(query) => setMessagesQuery(serializeFacetQuery(query))}
                placeholder="Search messages, or filter by type:, channel:, status:, tag:, owner:"
                table="messages"
                data-attr="messaging-hub-messages-search"
            />
            <SavedViewTabs
                table="messages"
                builtIns={builtIns}
                activeViewId={hub.messagesView ?? 'all'}
                query={hub.messagesQuery}
                onSelect={(viewId, saved, query) =>
                    saved
                        ? setMessagesView(saved.id, saved.query)
                        : setMessagesView(viewId === 'all' ? null : viewId, query)
                }
            />
            {overviewLoadFailed ? (
                <OverviewLoadError />
            ) : !overview ? (
                <LemonSkeleton className="h-64 w-full" />
            ) : (
                <LemonTable<MessagingMessageApi>
                    data-attr="messaging-hub-messages-table"
                    dataSource={displayedMessages}
                    columns={columns}
                    rowKey="workflow_id"
                    loading={overviewLoading}
                    rowClassName={(message) => {
                        const tone = messageTone(message)
                        return clsx(
                            'group cursor-pointer',
                            tone === 'danger' && 'bg-[color-mix(in_oklab,var(--danger)_5%,transparent)]',
                            tone === 'warning' && 'bg-[color-mix(in_oklab,var(--warning)_5%,transparent)]'
                        )
                    }}
                    onRow={() => ({ onClick: clickRowLink, onAuxClick: clickRowLink })}
                    pagination={{
                        controlled: true,
                        pageSize: MESSAGES_PAGE_SIZE,
                        currentPage: Math.floor(hub.messagesStart / MESSAGES_PAGE_SIZE) + 1,
                        entryCount: overview.count,
                        onBackward:
                            hub.messagesStart > 0
                                ? () => setMessagesStart(hub.messagesStart - MESSAGES_PAGE_SIZE)
                                : undefined,
                        onForward:
                            hasMore && !pagingCapped
                                ? () => setMessagesStart(hub.messagesStart + MESSAGES_PAGE_SIZE)
                                : undefined,
                    }}
                    emptyState={
                        messagesQuery.filters.length || messagesQuery.text
                            ? 'No messages match these filters.'
                            : 'No messages in this view.'
                    }
                />
            )}
            {pagingCapped && (
                <span className="text-xs text-secondary" data-attr="messaging-hub-messages-paging-cap">
                    {`Paging stops at ${humanFriendlyNumber(MAX_OFFSET + MESSAGES_PAGE_SIZE)} messages. Narrow the filters or the range to see the rest.`}
                </span>
            )}
        </section>
    )
}
