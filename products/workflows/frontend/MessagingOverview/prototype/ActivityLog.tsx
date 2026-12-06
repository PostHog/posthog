// PROTOTYPE (throwaway): one send log across workflows, broadcasts and transactional email. It reads the real
// project-wide email log, names each send's message from the overview's message list, and filters the loaded sends
// with a facet search bar and saved views. A row click opens the real delivery details; a clicked email's replay
// pill opens the Email → Click → Session replay journey.
import clsx from 'clsx'
import { useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { IconChevronRight, IconCursor, IconEye, IconRewindPlay } from '@posthog/icons'
import { LemonButton, LemonTable, LemonTag, LemonTagType, Tooltip } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { projectLogic } from 'scenes/projectLogic'

import { transactionalEmailLogList } from 'products/messaging/frontend/generated/api'
import type {
    EmailDeliveryStatusEnumApi,
    TransactionalEmailLogEntryApi,
} from 'products/messaging/frontend/generated/api.schemas'
import type {
    MessagingFilterOptionApi,
    MessagingOverviewKindEnumApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { FacetDefinition, FacetFilter, FacetSearchValue, createFacetMatcher } from './FacetSearchBar/facetQuery'
import { FacetSearchBar } from './FacetSearchBar/FacetSearchBar'
import { TargetLink, clickRowLink, useOpenMessage } from './OpenMessage'
import { PrototypeKindIcon } from './PrototypeKindIcon'
import type { JourneyInput } from './replay/replayJourney'
import { PrototypeSavedViewTabs } from './savedViews/PrototypeSavedViewTabs'
import { PrototypeSavedView, usePrototypeSavedViews } from './savedViews/usePrototypeSavedViews'

const PAGE = 100

const STATUS: Record<EmailDeliveryStatusEnumApi, { label: string; type: LemonTagType }> = {
    queued: { label: 'Queued', type: 'muted' },
    sent: { label: 'Sent', type: 'default' },
    delivered: { label: 'Delivered', type: 'success' },
    bounced: { label: 'Bounced', type: 'danger' },
    failed: { label: 'Failed', type: 'danger' },
    complained: { label: 'Marked as spam', type: 'warning' },
}

const TYPE_LABELS: Record<string, string> = {
    workflow: 'Workflow',
    broadcast: 'Broadcast',
    transactional: 'Transactional',
}

export interface ActivityRow extends TransactionalEmailLogEntryApi {
    kind: MessagingOverviewKindEnumApi | null
    messageName: string
}

export function journeyInput(row: ActivityRow): JourneyInput {
    return {
        sendId: row.message_id,
        recipient: row.recipient,
        messageName: row.messageName,
        sentAt: row.created_at,
        sendingDomain: row.sending_domain,
        opened: row.opened,
        clicked: row.clicked,
        sample: false,
    }
}

const ACTIVITY_FACETS: FacetDefinition<ActivityRow>[] = [
    {
        key: 'status',
        label: 'Status',
        description: 'Delivered, bounced, failed, marked as spam, sent or queued',
        getValues: (row) => [row.status],
        formatValue: (value) => STATUS[value.toLowerCase() as EmailDeliveryStatusEnumApi]?.label ?? value,
        normalizeValue: (value) => value.toLowerCase(),
        showOnFocus: true,
    },
    {
        key: 'type',
        aliases: ['kind'],
        label: 'Type',
        description: 'Workflow, broadcast or transactional',
        getValues: (row) => (row.kind ? [row.kind] : []),
        formatValue: (value) => TYPE_LABELS[value.toLowerCase()] ?? value,
        normalizeValue: (value) => value.toLowerCase(),
        showOnFocus: true,
    },
    {
        key: 'message',
        label: 'Message',
        description: 'The message that sent the email',
        getValues: (row) => [row.messageName],
        showOnFocus: true,
    },
    {
        key: 'recipient',
        aliases: ['to'],
        label: 'Recipient',
        description: 'The address the email went to',
        getValues: (row) => (row.recipient ? [row.recipient] : []),
        freeTextValues: true,
    },
    {
        key: 'domain',
        label: 'Sending domain',
        description: 'The domain the email was sent from',
        getValues: (row) => (row.sending_domain ? [row.sending_domain] : []),
    },
    {
        key: 'clicked',
        label: 'Clicked',
        description: 'Yes or no',
        getValues: (row) => [row.clicked ? 'yes' : 'no'],
        formatValue: (value) => (value.toLowerCase() === 'yes' ? 'Yes' : 'No'),
        normalizeValue: (value) => value.toLowerCase(),
        pinnedValues: ['yes', 'no'],
        showOnFocus: true,
    },
    {
        key: 'replay',
        label: 'Session replay',
        description: 'Available when the email led to a session',
        getValues: (row) => (row.clicked ? ['available'] : []),
        formatValue: () => 'Available',
        normalizeValue: (value) => value.toLowerCase(),
        pinnedValues: ['available'],
    },
]

const matchesText = (row: ActivityRow, text: string): boolean => {
    const lowered = text.toLowerCase()
    return (
        row.recipient.toLowerCase().includes(lowered) ||
        row.messageName.toLowerCase().includes(lowered) ||
        row.message_id.toLowerCase().includes(lowered)
    )
}

const builtIn = (id: string, name: string, filters: FacetFilter[] = []): PrototypeSavedView => ({
    id,
    name,
    value: { filters, text: '' },
    builtIn: true,
})
const pill = (facet: string, value: string): FacetFilter => ({ facet, value, negated: false })

const BUILT_IN_VIEWS: PrototypeSavedView[] = [
    builtIn('all', 'All'),
    builtIn('problems', 'Bounced or failed', [
        pill('status', 'bounced'),
        pill('status', 'failed'),
        pill('status', 'complained'),
    ]),
    builtIn('clicked', 'Clicked', [pill('clicked', 'yes')]),
    builtIn('replays', 'With session replay', [pill('replay', 'available')]),
]

function ReplayPill({ row }: { row: ActivityRow }): JSX.Element {
    const { open } = useOpenMessage()
    if (!row.clicked) {
        return <span className="text-tertiary">-</span>
    }
    return (
        <LemonButton
            size="xsmall"
            type="secondary"
            icon={<IconRewindPlay />}
            onClick={(event) => {
                event.stopPropagation()
                open({
                    view: 'journey',
                    id: row.message_id,
                    name: `${row.messageName} · what the click led to`,
                    journey: journeyInput(row),
                })
            }}
            data-attr="prototype-activity-replay"
        >
            Replay
        </LemonButton>
    )
}

export function ActivityLog({ options }: { options: MessagingFilterOptionApi[] }): JSX.Element {
    const { currentProjectId } = useValues(projectLogic)
    const [entries, setEntries] = useState<TransactionalEmailLogEntryApi[] | null>(null)
    const [hasMore, setHasMore] = useState(false)
    const [loading, setLoading] = useState(false)
    const [failed, setFailed] = useState(false)
    const [offset, setOffset] = useState(0)
    const saved = usePrototypeSavedViews({
        storageKey: 'activity',
        builtIns: BUILT_IN_VIEWS,
        facets: ACTIVITY_FACETS,
        queryParam: 'aq',
        textParam: 'as',
        viewParam: 'aview',
    })

    const byId = useMemo(() => new Map(options.map((option) => [option.workflow_id, option])), [options])

    useEffect(() => {
        if (!currentProjectId) {
            return
        }
        let cancelled = false
        setLoading(true)
        setFailed(false)
        transactionalEmailLogList(String(currentProjectId), {
            date_from: dayjs().subtract(30, 'day').toISOString(),
            date_to: dayjs().toISOString(),
            limit: PAGE,
            offset,
        })
            .then((page) => {
                if (cancelled) {
                    return
                }
                setEntries((previous) => (offset === 0 ? [...page.results] : [...(previous ?? []), ...page.results]))
                setHasMore(page.has_more)
            })
            .catch(() => !cancelled && setFailed(true))
            .finally(() => !cancelled && setLoading(false))
        return () => {
            cancelled = true
        }
    }, [currentProjectId, offset])

    const rows: ActivityRow[] = useMemo(
        () =>
            (entries ?? []).map((entry): ActivityRow => {
                const option = byId.get(entry.workflow_id)
                return {
                    ...entry,
                    kind: option?.kind ?? (entry.code_email_id ? 'transactional' : null),
                    messageName: option?.name ?? entry.template_name ?? 'Unknown message',
                }
            }),
        [entries, byId]
    )
    const shown = useMemo(
        () => rows.filter(createFacetMatcher(saved.value, ACTIVITY_FACETS, matchesText)),
        [rows, saved.value]
    )
    const viewCounts = useMemo(() => {
        const counts: Record<string, number> = {}
        for (const view of saved.views) {
            counts[view.id] = rows.filter(createFacetMatcher(view.value, ACTIVITY_FACETS, matchesText)).length
        }
        return counts
    }, [rows, saved.views])
    const setValue = (value: FacetSearchValue): void => saved.setValue(value)

    return (
        <section className="flex min-w-0 flex-col gap-2" data-attr="prototype-activity">
            <div className="flex flex-wrap items-center gap-2">
                <div className="min-w-80 flex-1" data-attr="prototype-activity-search">
                    <FacetSearchBar<ActivityRow>
                        facets={ACTIVITY_FACETS}
                        items={rows}
                        value={saved.value}
                        onChange={setValue}
                        matchesText={matchesText}
                        placeholder="Search recipient or message, or filter by status:, type:, clicked:, replay:"
                        dataAttr="prototype-activity-facets"
                    />
                </div>
                <span className="text-xs text-tertiary">
                    Last 30 days · {rows.length}
                    {hasMore ? '+' : ''} emails loaded
                </span>
            </div>
            <PrototypeSavedViewTabs saved={saved} viewCounts={viewCounts} dataAttr="prototype-activity-views" />
            <LemonTable<ActivityRow>
                data-attr="prototype-activity-table"
                dataSource={shown}
                loading={loading && entries === null}
                rowKey="message_id"
                rowClassName={(row) =>
                    clsx(
                        'group cursor-pointer',
                        (row.status === 'bounced' || row.status === 'failed') && 'bg-danger-highlight/40'
                    )
                }
                onRow={() => ({ onClick: clickRowLink })}
                emptyState={
                    failed
                        ? "Couldn't load the send log. Try again in a moment."
                        : 'No email was sent in the last 30 days with these filters.'
                }
                pagination={{ pageSize: 50 }}
                columns={[
                    {
                        title: 'Sent',
                        key: 'created_at',
                        width: 140,
                        render: (_, row) => (
                            <Tooltip title={dayjs(row.created_at).format('LLLL')}>
                                <span className="whitespace-nowrap tabular-nums text-secondary">
                                    {dayjs(row.created_at).format('MMM D, HH:mm')}
                                </span>
                            </Tooltip>
                        ),
                    },
                    {
                        title: 'Message',
                        key: 'message',
                        render: (_, row) => (
                            <div className="flex min-w-0 items-center gap-2">
                                {row.kind ? (
                                    <span className="scale-[0.8]">
                                        <PrototypeKindIcon kind={row.kind} isCodeSend={!!row.code_email_id} />
                                    </span>
                                ) : null}
                                <span className="max-w-[18rem] truncate font-medium" title={row.messageName}>
                                    {row.messageName}
                                </span>
                            </div>
                        ),
                    },
                    {
                        title: 'Recipient',
                        key: 'recipient',
                        render: (_, row) => (
                            <TargetLink
                                target={{
                                    view: 'send',
                                    id: row.message_id,
                                    name: `${row.messageName} · ${row.recipient}`,
                                    kind: row.kind ?? 'transactional',
                                }}
                                className="block max-w-[16rem] truncate text-primary hover:underline"
                            >
                                {row.recipient || 'Unknown recipient'}
                            </TargetLink>
                        ),
                    },
                    {
                        title: 'Status',
                        key: 'status',
                        render: (_, row) => (
                            <div className="flex items-center gap-1.5">
                                <LemonTag size="small" type={STATUS[row.status].type}>
                                    {STATUS[row.status].label}
                                </LemonTag>
                                {row.opened && (
                                    <Tooltip title="Opened">
                                        <IconEye className="text-secondary" />
                                    </Tooltip>
                                )}
                                {row.clicked && (
                                    <Tooltip title="Clicked a link">
                                        <IconCursor className="text-secondary" />
                                    </Tooltip>
                                )}
                                {row.reason && (
                                    <span className="max-w-40 truncate text-xs text-tertiary" title={row.reason}>
                                        {row.reason}
                                    </span>
                                )}
                            </div>
                        ),
                    },
                    {
                        title: 'Session replay',
                        key: 'replay',
                        tooltip: 'What a clicked email led to, from the click to the session in your product.',
                        render: (_, row) => <ReplayPill row={row} />,
                    },
                    {
                        title: 'Sending domain',
                        key: 'domain',
                        render: (_, row) => <span className="text-secondary">{row.sending_domain || '-'}</span>,
                    },
                    {
                        key: 'chevron',
                        width: 0,
                        render: () => (
                            <IconChevronRight className="text-lg text-tertiary opacity-0 transition-all group-hover:translate-x-0.5 group-hover:opacity-100" />
                        ),
                    },
                ]}
            />
            {hasMore && (
                <LemonButton
                    type="secondary"
                    size="small"
                    center
                    loading={loading}
                    onClick={() => setOffset((entries ?? []).length)}
                    data-attr="prototype-activity-more"
                >
                    Load more
                </LemonButton>
            )}
        </section>
    )
}
