// PROTOTYPE (throwaway): the right canvas of Variant B. Everything that sends, grouped by what needs you.
import { useState } from 'react'

import { IconArrowRight, IconPlus, IconSparkles } from '@posthog/icons'
import { LemonButton, LemonMenu, LemonSegmentedButton, LemonTag, Link } from '@posthog/lemon-ui'

import {
    CREATED_VIA_LABEL,
    ITEMS,
    ItemStatus,
    LINKS,
    MessagingItem,
    SOURCE_FILTER_OPTIONS,
    SourceFilter,
    formatNumber,
} from '../prototypeData'
import { SourceTag } from '../shared/SourceTag'

const GROUPS: { status: ItemStatus; title: string }[] = [
    { status: 'attention', title: 'Needs attention' },
    { status: 'live', title: 'Live' },
    { status: 'scheduled', title: 'Scheduled' },
    { status: 'paused', title: 'Paused' },
    { status: 'draft', title: 'Drafts' },
]

const STATUS_PILL: Record<
    ItemStatus,
    { label: string; type: 'success' | 'warning' | 'muted' | 'highlight' | 'danger' }
> = {
    attention: { label: 'Rejections', type: 'danger' },
    live: { label: 'Live', type: 'success' },
    scheduled: { label: 'Scheduled', type: 'highlight' },
    paused: { label: 'Paused', type: 'warning' },
    draft: { label: 'Draft', type: 'muted' },
}

function ItemRow({ item }: { item: MessagingItem }): JSX.Element {
    const via = CREATED_VIA_LABEL[item.createdVia]
    return (
        <Link
            to={item.href}
            subtle
            className="group flex flex-wrap items-center gap-x-3 gap-y-1 border-b px-3 py-2.5 last:border-b-0 hover:bg-surface-secondary"
        >
            <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-primary">{item.name}</span>
                    <SourceTag source={item.source} />
                    <LemonTag type={STATUS_PILL[item.status].type} size="small">
                        {STATUS_PILL[item.status].label}
                    </LemonTag>
                    {via && (
                        <LemonTag type="none" size="small" icon={<IconSparkles />}>
                            {via}
                        </LemonTag>
                    )}
                </div>
                <div className="truncate text-xs text-secondary">{item.summary}</div>
            </div>
            <div className="text-right text-xs text-secondary">
                <div className="text-sm font-semibold text-primary">{formatNumber(item.sent30d)}</div>
                <div>sent in 30 days</div>
            </div>
            <IconArrowRight className="shrink-0 text-secondary group-hover:text-primary" />
        </Link>
    )
}

export function OperationalCanvas(): JSX.Element {
    const [source, setSource] = useState<SourceFilter>('all')
    const items = ITEMS.filter((item) => source === 'all' || item.source === source)
    return (
        <div className="flex min-w-0 flex-col gap-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <LemonSegmentedButton<SourceFilter>
                    size="small"
                    value={source}
                    onChange={setSource}
                    options={SOURCE_FILTER_OPTIONS}
                />
                <LemonMenu
                    items={[
                        { label: 'Workflow', to: LINKS.workflowNew },
                        { label: 'Broadcast', to: LINKS.broadcastNew },
                        { label: 'Transactional email', to: LINKS.transactionalNew },
                    ]}
                >
                    <LemonButton type="primary" size="small" icon={<IconPlus />}>
                        New
                    </LemonButton>
                </LemonMenu>
            </div>
            {GROUPS.map((group) => {
                const groupItems = items.filter((item) => item.status === group.status)
                if (groupItems.length === 0) {
                    return null
                }
                return (
                    <section key={group.status} className="flex flex-col gap-1.5">
                        <h4 className="m-0 text-sm font-semibold">
                            {group.title} <span className="font-normal text-secondary">· {groupItems.length}</span>
                        </h4>
                        <div
                            className={`overflow-hidden rounded border bg-surface-primary ${
                                group.status === 'attention' ? 'border-danger' : ''
                            }`}
                        >
                            {groupItems.map((item) => (
                                <ItemRow key={item.id} item={item} />
                            ))}
                        </div>
                    </section>
                )
            })}
        </div>
    )
}
