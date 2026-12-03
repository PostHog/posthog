import { LemonTag, Link } from '@posthog/lemon-ui'

import { cn } from 'lib/utils/css-classes'

import { PersonDisplay } from 'products/persons/frontend/components/PersonDisplay'

import type { TraceListItemApi, TracePersonApi, TracePreviewApi } from '../../../generated/api.schemas'
import { type TraceCellLoad, statusOf, valueOf } from '../../shared/cellLoads'
import { formatCostUsd } from '../../shared/formatCost'
import { formatLatencyMs } from '../../trace/components/formatStats'
import { ShortTimestamp } from '../../trace/components/ShortTimestamp'
import { TraceCellValue } from '../../traces/components/TraceCellValue'
import { MISSING_REASON_LABELS } from '../../traces/components/TracePreviewCell'
import { HomeSection } from './HomeSection'
import { HomeSectionMessage } from './HomeSectionMessage'
import { HomeSectionRetry } from './HomeSectionRetry'
import { HomeSectionSkeleton } from './HomeSectionSkeleton'

export interface ToReviewSectionProps {
    /** Null while the traces load, or after a failed read. */
    items: TraceListItemApi[] | null
    /** True while a read is in flight, so rows of the previous range never show. */
    loading: boolean
    failure: 'error' | 'forbidden' | null
    previews: ReadonlyMap<string, TraceCellLoad<TracePreviewApi>>
    people: ReadonlyMap<string, TraceCellLoad<TracePersonApi | null>>
    onRetry: () => void
    traceHref: (item: TraceListItemApi) => string
    viewAllHref: string
}

const SKELETON_ROWS = 6
const CELL_FAILED = 'Could not load this. Change the range or reload the page to try again.'

function Quote({ preview }: { preview: TracePreviewApi | null }): JSX.Element {
    if (preview?.input) {
        return (
            // The preview holds customer prompts, so autocapture must not record it.
            <span title={preview.input} className="ph-no-capture min-w-0 flex-1 truncate text-secondary">
                {preview.input}
            </span>
        )
    }
    return (
        <span className="min-w-0 flex-1 truncate text-muted">
            {preview?.inputMissingReason ? MISSING_REASON_LABELS[preview.inputMissingReason] : 'No input'}
        </span>
    )
}

function Person({ person }: { person: TracePersonApi }): JSX.Element {
    return (
        // The label names a customer's end user, so autocapture must not record it.
        <span className="ph-no-capture min-w-0 truncate" title={person.label}>
            <PersonDisplay
                person={{ distinct_id: person.distinctId, properties: {} }}
                displayName={person.label}
                withIcon="xs"
                noLink
                noPopover
            />
        </span>
    )
}

function TraceRow({
    item,
    preview,
    person,
    href,
}: {
    item: TraceListItemApi
    preview: TraceCellLoad<TracePreviewApi> | undefined
    person: TraceCellLoad<TracePersonApi | null> | undefined
    href: string
}): JSX.Element {
    const { latencyMs, costUsd } = item.totals
    const personValue = valueOf(person)
    return (
        <Link
            to={href}
            subtle
            className="flex min-w-0 flex-col gap-1 rounded p-1 hover:bg-surface-secondary"
            // pinned: data-attrs feed autocapture; dashboards and tests find the row by this value
            data-attr="home-to-review-trace"
        >
            <div className="flex min-w-0 items-center gap-2">
                <span
                    className={cn(
                        'ph-no-capture min-w-0 truncate',
                        item.name === null ? 'text-muted' : 'font-semibold'
                    )}
                    title={item.name ?? undefined}
                >
                    {item.name ?? 'Untitled trace'}
                </span>
                {item.hasError ? (
                    <LemonTag type="danger" size="small" className="shrink-0">
                        Error
                    </LemonTag>
                ) : null}
                {item.isSlow ? (
                    <LemonTag type="warning" size="small" className="shrink-0">
                        Slow
                    </LemonTag>
                ) : null}
                <span className="ml-auto shrink-0 whitespace-nowrap text-xs tabular-nums text-secondary" translate="no">
                    {latencyMs !== null ? formatLatencyMs(latencyMs) : '-'} ·{' '}
                    {costUsd !== null ? formatCostUsd(costUsd) : '-'}
                </span>
            </div>
            <div className="flex min-w-0 items-center gap-2 text-xs">
                <TraceCellValue status={statusOf(preview)} skeletonWidth="w-48" failedMessage={CELL_FAILED}>
                    <Quote preview={valueOf(preview)} />
                </TraceCellValue>
                {/* Capped at half the row, so a long person label truncates before the quote does. */}
                <span className="ml-auto flex max-w-1/2 min-w-0 items-center gap-1 text-secondary">
                    <span className="shrink-0">
                        <ShortTimestamp time={item.createdAt} showPopover={false} />
                    </span>
                    <span className="shrink-0">·</span>
                    <TraceCellValue status={statusOf(person)} skeletonWidth="w-20" failedMessage={CELL_FAILED}>
                        {personValue ? <Person person={personValue} /> : null}
                    </TraceCellValue>
                </span>
            </div>
        </Link>
    )
}

function Body({ items, loading, failure, previews, people, onRetry, traceHref }: ToReviewSectionProps): JSX.Element {
    if (failure === 'forbidden') {
        return <HomeSectionMessage text="You don't have access to traces" />
    }
    if (failure === 'error') {
        return (
            <HomeSectionRetry
                text="Could not load the traces to review"
                onRetry={onRetry}
                // pinned: data-attrs feed autocapture; tests find the retry by this value
                data-attr="home-to-review-retry"
            />
        )
    }
    if (loading || items === null) {
        return <HomeSectionSkeleton rows={SKELETON_ROWS} rowHeight="h-10" />
    }
    if (items.length === 0) {
        return <HomeSectionMessage text="Nothing to review in this range" />
    }
    return (
        <div className="flex flex-col gap-1">
            {items.map((item) => (
                <TraceRow
                    key={item.id}
                    item={item}
                    preview={previews.get(item.id)}
                    person={people.get(item.id)}
                    href={traceHref(item)}
                />
            ))}
        </div>
    )
}

export function ToReviewSection(props: ToReviewSectionProps): JSX.Element {
    return (
        <HomeSection
            title="To review"
            viewAllHref={props.viewAllHref}
            // pinned: data-attrs feed autocapture; dashboards and tests find the link and the section by these values
            viewAllDataAttr="home-to-review-view-all"
            data-attr="home-section-to-review"
        >
            <Body {...props} />
        </HomeSection>
    )
}
