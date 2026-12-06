// PROTOTYPE (throwaway): the unified Messages table. A full row click opens the message, the leading icon says
// what kind it is and glows when it needs attention, and the Tags column edits real tags in place. Type filters,
// search and saved views drive the overview's real message filter.
import clsx from 'clsx'
import { useActions, useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { IconBookmark, IconChevronRight, IconPlus, IconSearch, IconX } from '@posthog/icons'
import {
    LemonButton,
    LemonInput,
    LemonSegmentedButton,
    LemonTable,
    LemonTableColumns,
    LemonTag,
} from '@posthog/lemon-ui'
import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { LemonTabs } from 'lib/lemon-ui/LemonTabs'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type {
    MessagingMessageApi,
    MessagingOverviewApi,
    MessagingOverviewKindEnumApi,
} from 'products/workflows/frontend/generated/api.schemas'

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
    MESSAGING_MAX_SELECTED,
    MESSAGING_PAGE_SIZE,
    MessagingDateRange,
    MessagingTab,
    messagingOverviewLogic,
} from '../messagingOverviewLogic'
import { TargetLink, clickRowLink, targetForMessage } from './OpenMessage'
import { PrototypeKindIcon } from './PrototypeKindIcon'
import { PrototypeParams, TypeFilter, setPrototypeParams, usePrototypeParams } from './prototypeParams'
import { PrototypeTags, usePrototypeTags } from './prototypeTags'

const STATUS_TABS: { key: MessagingTab; label: string }[] = [
    { key: 'all', label: 'All' },
    { key: 'needs_attention', label: 'Needs attention' },
    { key: 'live', label: 'Live' },
    { key: 'scheduled', label: 'Scheduled' },
    { key: 'paused', label: 'Paused' },
    { key: 'drafts', label: 'Drafts' },
]

const TYPE_OPTIONS: { value: TypeFilter; label: string }[] = [
    { value: 'all', label: 'All' },
    { value: 'workflow', label: 'Workflows' },
    { value: 'broadcast', label: 'Broadcasts' },
    { value: 'transactional', label: 'Transactional' },
]

interface SavedView {
    key: string
    name: string
    tab: MessagingTab
    type: TypeFilter
    q: string
    tag: string
}

// In memory only: the prototype shows how custom views would grow out of the filters, not how they persist.
let savedViews: SavedView[] = []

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

function columns(tags: PrototypeTags): LemonTableColumns<MessagingMessageApi> {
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
                            onTagClick={(tag) => setPrototypeParams({ tag })}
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

/** Which messages the filters pick, from the full option list. Null leaves the overview unfiltered. */
function filteredIds(
    overview: MessagingOverviewApi,
    params: PrototypeParams,
    tagsById: Record<string, string[]> | null
): string[] | null {
    if (params.type === 'all' && !params.q.trim() && !params.tag) {
        return null
    }
    const query = params.q.trim().toLowerCase()
    return overview.filter_options
        .filter((option) => params.type === 'all' || option.kind === (params.type as MessagingOverviewKindEnumApi))
        .filter((option) => !query || option.name.toLowerCase().includes(query))
        .filter((option) => !params.tag || (tagsById?.[option.workflow_id] ?? []).includes(params.tag))
        .map((option) => option.workflow_id)
}

function SaveViewButton({ onSave }: { onSave: (name: string) => void }): JSX.Element {
    const [naming, setNaming] = useState(false)
    const [name, setName] = useState('')
    if (!naming) {
        return (
            <LemonButton
                size="xsmall"
                type="tertiary"
                icon={<IconPlus />}
                onClick={() => setNaming(true)}
                data-attr="prototype-save-view"
            >
                Save view
            </LemonButton>
        )
    }
    const save = (): void => {
        if (name.trim()) {
            onSave(name.trim())
        }
        setNaming(false)
        setName('')
    }
    return (
        <div className="flex items-center gap-1">
            <LemonInput
                size="xsmall"
                autoFocus
                placeholder="Name this view"
                value={name}
                onChange={setName}
                onPressEnter={save}
                onBlur={() => !name.trim() && setNaming(false)}
                className="w-40"
            />
            <LemonButton size="xsmall" type="primary" onClick={save}>
                Save
            </LemonButton>
        </div>
    )
}

export function MessagesTable({
    overview,
    compact = false,
    title,
    actions,
}: {
    overview: MessagingOverviewApi
    /** Fewer rows per screen for a home canvas. */
    compact?: boolean
    title?: string
    actions?: JSX.Element
}): JSX.Element {
    const { params: overviewParams, overviewLoading } = useValues(messagingOverviewLogic)
    const { setTab, setPage, setWorkflowIds, setDateRange } = useActions(messagingOverviewLogic)
    const prototypeParams = usePrototypeParams()
    const tags = usePrototypeTags()
    const [views, setViews] = useState<SavedView[]>(savedViews)
    const pageCount = Math.max(1, Math.ceil(overview.count / MESSAGING_PAGE_SIZE))

    const ids = useMemo(
        () => filteredIds(overview, prototypeParams, tags.tagsById),
        [overview.filter_options, prototypeParams.type, prototypeParams.q, prototypeParams.tag, tags.tagsById]
    )
    const noMatch = ids !== null && ids.length === 0
    const tooMany = ids !== null && ids.length > MESSAGING_MAX_SELECTED

    useEffect(() => {
        const next = ids === null || ids.length === 0 || tooMany ? null : ids
        const current = overviewParams.workflowIds
        const same =
            (next === null && current === null) ||
            (next !== null &&
                current !== null &&
                next.length === current.length &&
                next.every((id) => current.includes(id)))
        if (!same && !(noMatch && current === null)) {
            setWorkflowIds(next)
        }
    }, [ids])

    const rows = noMatch
        ? []
        : tooMany
          ? overview.messages.filter((message) => {
                const q = prototypeParams.q.trim().toLowerCase()
                return (
                    (prototypeParams.type === 'all' || message.kind === prototypeParams.type) &&
                    (!q || message.name.toLowerCase().includes(q))
                )
            })
          : overview.messages

    const typeCounts = useMemo(() => {
        const counts: Record<string, number> = { all: overview.filter_options.length }
        for (const option of overview.filter_options) {
            counts[option.kind] = (counts[option.kind] ?? 0) + 1
        }
        return counts
    }, [overview.filter_options])

    const activeView = views.find(
        (view) =>
            view.tab === overviewParams.tab &&
            view.type === prototypeParams.type &&
            view.q === prototypeParams.q &&
            view.tag === prototypeParams.tag
    )

    const saveView = (name: string): void => {
        savedViews = [
            ...savedViews,
            {
                key: `view:${savedViews.length + 1}`,
                name,
                tab: overviewParams.tab,
                type: prototypeParams.type,
                q: prototypeParams.q,
                tag: prototypeParams.tag,
            },
        ]
        setViews(savedViews)
    }

    return (
        <section className="flex min-w-0 flex-col gap-2" data-attr="prototype-messages">
            {(title || actions) && (
                <div className="flex items-center gap-2">
                    {title && <h3 className="m-0 text-base font-semibold">{title}</h3>}
                    <div className="ml-auto flex items-center gap-1">{actions}</div>
                </div>
            )}
            <div className="flex flex-wrap items-center gap-2">
                <LemonSegmentedButton<TypeFilter>
                    size="small"
                    value={prototypeParams.type}
                    onChange={(type) => setPrototypeParams({ type })}
                    options={TYPE_OPTIONS.map((option) => ({
                        value: option.value,
                        label: (
                            <span className="flex items-center gap-1.5">
                                {option.label}
                                <span className="text-xs text-tertiary tabular-nums">
                                    {typeCounts[option.value] ?? 0}
                                </span>
                            </span>
                        ),
                        'data-attr': `prototype-type-${option.value}`,
                    }))}
                />
                <LemonInput
                    type="search"
                    size="small"
                    prefix={<IconSearch />}
                    placeholder="Search messages"
                    value={prototypeParams.q}
                    onChange={(q) => setPrototypeParams({ q })}
                    className="w-56"
                    data-attr="prototype-search"
                />
                {prototypeParams.tag && (
                    <LemonTag
                        type="highlight"
                        closable
                        onClose={() => setPrototypeParams({ tag: '' })}
                        data-attr="prototype-tag-filter"
                    >
                        {`Tag: ${prototypeParams.tag}`}
                    </LemonTag>
                )}
                <div className="ml-auto">
                    <LemonSegmentedButton<MessagingDateRange>
                        size="small"
                        value={overviewParams.dateRange}
                        onChange={setDateRange}
                        options={MESSAGING_DATE_RANGES.map((range) => ({ value: range, label: range }))}
                    />
                </div>
            </div>
            <LemonTabs<string>
                activeKey={activeView?.key ?? overviewParams.tab}
                onChange={(key) => {
                    const view = views.find((candidate) => candidate.key === key)
                    if (view) {
                        setPrototypeParams({ type: view.type, q: view.q, tag: view.tag })
                        if (view.tab !== overviewParams.tab) {
                            setTab(view.tab)
                        }
                    } else {
                        setTab(key as MessagingTab)
                    }
                }}
                data-attr="messaging-overview-tabs"
                rightSlot={<SaveViewButton onSave={saveView} />}
                tabs={[
                    ...STATUS_TABS.map((tab) => ({
                        key: tab.key,
                        label: (
                            <span className="flex items-center gap-1.5">
                                {tab.label}
                                <span
                                    className={clsx(
                                        'rounded-full px-1.5 text-xs tabular-nums',
                                        tab.key === 'needs_attention' && (overview.tab_counts.needs_attention ?? 0) > 0
                                            ? 'bg-warning-highlight text-warning'
                                            : 'bg-surface-secondary text-secondary'
                                    )}
                                >
                                    {overview.tab_counts[tab.key] ?? 0}
                                </span>
                            </span>
                        ),
                    })),
                    ...views.map((view) => ({
                        key: view.key,
                        label: (
                            <span className="flex items-center gap-1" data-attr="prototype-saved-view">
                                <IconBookmark className="text-tertiary" />
                                {view.name}
                            </span>
                        ),
                    })),
                ]}
            />
            {tooMany && (
                <span className="text-xs text-tertiary">
                    {`More than ${MESSAGING_MAX_SELECTED} messages match, so the filter narrows this page only.`}
                </span>
            )}
            <LemonTable<MessagingMessageApi>
                data-attr="messaging-overview-table"
                dataSource={rows}
                columns={columns(tags)}
                rowKey="workflow_id"
                loading={overviewLoading}
                size={compact ? 'small' : undefined}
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
                            onClick={() => {
                                setPrototypeParams({ type: 'all', q: '', tag: '' })
                                setTab('all')
                            }}
                        >
                            Clear filters
                        </LemonButton>
                    </div>
                }
                pagination={
                    noMatch
                        ? undefined
                        : {
                              controlled: true,
                              pageSize: MESSAGING_PAGE_SIZE,
                              currentPage: overviewParams.page,
                              useUrl: false,
                              entryCount: overview.count,
                              onForward:
                                  overviewParams.page < pageCount ? () => setPage(overviewParams.page + 1) : undefined,
                              onBackward: overviewParams.page > 1 ? () => setPage(overviewParams.page - 1) : undefined,
                          }
                }
            />
        </section>
    )
}
