// PROTOTYPE (throwaway): one send log across workflows, broadcasts and transactional email. It reads the real
// project-wide email log (the same endpoint the transactional log uses, without its workflow filter), names each
// send's message from the overview's message list, and opens the real delivery details on a row click.
import clsx from 'clsx'
import { useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { IconChevronRight, IconCursor, IconEye, IconSearch } from '@posthog/icons'
import {
    LemonButton,
    LemonInput,
    LemonSegmentedButton,
    LemonSelect,
    LemonTable,
    LemonTag,
    LemonTagType,
    Tooltip,
} from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { useDebouncedValue } from 'lib/hooks/useDebouncedValue'
import { projectLogic } from 'scenes/projectLogic'

import { transactionalEmailLogList } from 'products/messaging/frontend/generated/api'
import type {
    EmailDeliveryStatusEnumApi,
    TransactionalEmailLogEntryApi,
    TransactionalEmailLogListStatus,
} from 'products/messaging/frontend/generated/api.schemas'
import type {
    MessagingFilterOptionApi,
    MessagingOverviewKindEnumApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { TargetLink, clickRowLink } from './OpenMessage'
import { PrototypeKindIcon } from './PrototypeKindIcon'
import { TypeFilter } from './prototypeParams'

const PAGE = 100

const STATUS: Record<EmailDeliveryStatusEnumApi, { label: string; type: LemonTagType }> = {
    queued: { label: 'Queued', type: 'muted' },
    sent: { label: 'Sent', type: 'default' },
    delivered: { label: 'Delivered', type: 'success' },
    bounced: { label: 'Bounced', type: 'danger' },
    failed: { label: 'Failed', type: 'danger' },
    complained: { label: 'Marked as spam', type: 'warning' },
}

interface Row extends TransactionalEmailLogEntryApi {
    kind: MessagingOverviewKindEnumApi | null
    messageName: string
}

export function ActivityLog({ options }: { options: MessagingFilterOptionApi[] }): JSX.Element {
    const { currentProjectId } = useValues(projectLogic)
    const [type, setType] = useState<TypeFilter>('all')
    const [status, setStatus] = useState<TransactionalEmailLogListStatus | null>(null)
    const [search, setSearch] = useState('')
    const debouncedSearch = useDebouncedValue(search, 350)
    const [entries, setEntries] = useState<TransactionalEmailLogEntryApi[] | null>(null)
    const [hasMore, setHasMore] = useState(false)
    const [loading, setLoading] = useState(false)
    const [failed, setFailed] = useState(false)
    const [offset, setOffset] = useState(0)

    const byId = useMemo(() => new Map(options.map((option) => [option.workflow_id, option])), [options])

    useEffect(() => {
        setOffset(0)
    }, [status, debouncedSearch])

    useEffect(() => {
        if (!currentProjectId) {
            return
        }
        let cancelled = false
        setLoading(true)
        setFailed(false)
        transactionalEmailLogList(String(currentProjectId), {
            search: debouncedSearch.trim() || undefined,
            status: status ?? undefined,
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
    }, [currentProjectId, status, debouncedSearch, offset])

    const rows: Row[] = useMemo(
        () =>
            (entries ?? [])
                .map((entry): Row => {
                    const option = byId.get(entry.workflow_id)
                    return {
                        ...entry,
                        kind: option?.kind ?? (entry.code_email_id ? 'transactional' : null),
                        messageName: option?.name ?? entry.template_name ?? 'Unknown message',
                    }
                })
                .filter((row) => type === 'all' || row.kind === type),
        [entries, byId, type]
    )

    const typeCounts = useMemo(() => {
        const counts: Record<string, number> = { all: entries?.length ?? 0 }
        for (const entry of entries ?? []) {
            const kind = byId.get(entry.workflow_id)?.kind ?? (entry.code_email_id ? 'transactional' : 'other')
            counts[kind] = (counts[kind] ?? 0) + 1
        }
        return counts
    }, [entries, byId])

    return (
        <section className="flex min-w-0 flex-col gap-2" data-attr="prototype-activity">
            <div className="flex flex-wrap items-center gap-2">
                <LemonSegmentedButton<TypeFilter>
                    size="small"
                    value={type}
                    onChange={setType}
                    options={[
                        { value: 'all', label: 'All' },
                        { value: 'workflow', label: 'Workflows' },
                        { value: 'broadcast', label: 'Broadcasts' },
                        { value: 'transactional', label: 'Transactional' },
                    ].map((option) => ({
                        value: option.value as TypeFilter,
                        label: (
                            <span className="flex items-center gap-1.5">
                                {option.label}
                                <span className="text-xs tabular-nums text-tertiary">
                                    {typeCounts[option.value] ?? 0}
                                </span>
                            </span>
                        ),
                        'data-attr': `prototype-activity-type-${option.value}`,
                    }))}
                />
                <LemonSelect<TransactionalEmailLogListStatus | null>
                    size="small"
                    value={status}
                    onChange={setStatus}
                    options={[
                        { value: null, label: 'Any status' },
                        { value: 'delivered', label: 'Delivered' },
                        { value: 'bounced', label: 'Bounced' },
                        { value: 'failed', label: 'Failed' },
                        { value: 'complained', label: 'Marked as spam' },
                        { value: 'sent', label: 'Sent' },
                        { value: 'queued', label: 'Queued' },
                    ]}
                    data-attr="prototype-activity-status"
                />
                <LemonInput
                    type="search"
                    size="small"
                    prefix={<IconSearch />}
                    placeholder="Search recipient or message ID"
                    value={search}
                    onChange={setSearch}
                    className="w-72"
                />
                <span className="ml-auto text-xs text-tertiary">Last 30 days · every email sent from this project</span>
            </div>
            <LemonTable<Row>
                data-attr="prototype-activity-table"
                dataSource={rows}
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
                                <span className="max-w-[20rem] truncate font-medium" title={row.messageName}>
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
                                className="truncate text-primary hover:underline"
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
                                {row.reason && <span className="text-xs text-tertiary">{row.reason}</span>}
                            </div>
                        ),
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
