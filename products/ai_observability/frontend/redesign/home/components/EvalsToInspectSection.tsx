import { ReactNode } from 'react'

import { LemonButton, LemonTag, Link } from '@posthog/lemon-ui'

import { humanFriendlyNumber } from 'lib/utils/numbers'

import type { AttentionReasonsEnumApi, EvaluationResultApi } from '../../../generated/api.schemas'
import { HomeSection } from './HomeSection'
import { HomeSectionMessage } from './HomeSectionMessage'
import { HomeSectionRetry } from './HomeSectionRetry'
import { HomeSectionSkeleton } from './HomeSectionSkeleton'

export type EvalsToInspectState = 'ok' | 'no_evals' | 'no_results' | 'range_too_long' | 'failed' | 'forbidden'

export interface EvalsToInspectSectionProps {
    /** The evals to show, in order. Null while the evals load, or after a failed read. */
    evaluations: EvaluationResultApi[] | null
    /** The overview's buckets, which each eval's trend values follow. */
    buckets: string[]
    /** True while a read is in flight, so rows of the previous range never show. */
    loading: boolean
    state: EvalsToInspectState
    onRetry: () => void
    viewAllHref: string
    createHref: string
    rowHref: (id: string) => string
    renderChange: (row: EvaluationResultApi) => ReactNode
    renderTrend: (row: EvaluationResultApi, buckets: string[]) => ReactNode
    formatHeadline: (row: EvaluationResultApi) => string
    /** What each reason an eval is listed for is called, as the evals page calls it. */
    attentionLabels: Record<AttentionReasonsEnumApi, string>
    /** The longest range evals compare, in days. */
    maxDays: number
}

const SKELETON_ROWS = 5

function EvalRow({
    row,
    buckets,
    rowHref,
    renderChange,
    renderTrend,
    formatHeadline,
    attentionLabels,
}: Pick<
    EvalsToInspectSectionProps,
    'buckets' | 'rowHref' | 'renderChange' | 'renderTrend' | 'formatHeadline' | 'attentionLabels'
> & {
    row: EvaluationResultApi
}): JSX.Element {
    return (
        <Link
            to={rowHref(row.id)}
            subtle
            className="flex min-w-0 items-center gap-3 rounded p-1 hover:bg-surface-secondary"
            // pinned: data-attrs feed autocapture; dashboards and tests find the row by this value
            data-attr="home-eval-row"
        >
            <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                {/* Tags wrap under a name too long to share the line, so the name keeps its room at a narrow width. */}
                <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
                    <span className="min-w-0 truncate font-semibold" title={row.name}>
                        {row.name}
                    </span>
                    {row.attentionReasons.map((reason) => (
                        <LemonTag
                            key={reason}
                            size="small"
                            type={reason === 'errored' ? 'danger' : 'warning'}
                            className="shrink-0"
                        >
                            {attentionLabels[reason]}
                        </LemonTag>
                    ))}
                </span>
                <span className="flex min-w-0 items-center gap-2 overflow-hidden text-xs text-secondary">
                    {renderChange(row)}
                    <span className="whitespace-nowrap tabular-nums">
                        {humanFriendlyNumber(row.gradedCount)} graded
                    </span>
                </span>
            </div>
            {/* A narrow section keeps the name readable and drops the sparkline, whose change is already in words. */}
            <div className="hidden w-24 shrink-0 @md:block">{renderTrend(row, buckets)}</div>
            <span className="min-w-16 shrink-0 whitespace-nowrap text-right text-sm font-semibold tabular-nums">
                {formatHeadline(row)}
            </span>
        </Link>
    )
}

function Body({
    evaluations,
    loading,
    state,
    onRetry,
    createHref,
    maxDays,
    ...rowProps
}: Omit<EvalsToInspectSectionProps, 'viewAllHref'>): JSX.Element {
    if (state === 'range_too_long') {
        return <HomeSectionMessage text={`Evals compare at most ${maxDays} days`} />
    }
    if (state === 'forbidden') {
        return <HomeSectionMessage text="You don't have access to evals" />
    }
    if (state === 'failed') {
        return (
            <HomeSectionRetry
                text="Could not load the evals"
                onRetry={onRetry}
                // pinned: data-attrs feed autocapture; tests find the retry by this value
                data-attr="home-evals-retry"
            />
        )
    }
    if (loading || evaluations === null) {
        return <HomeSectionSkeleton rows={SKELETON_ROWS} rowHeight="h-10" />
    }
    if (state === 'no_evals') {
        return (
            <HomeSectionMessage text="No evals yet">
                <LemonButton
                    size="xsmall"
                    type="primary"
                    to={createHref}
                    // pinned: data-attrs feed autocapture; dashboards find the create button by this value
                    data-attr="home-evals-create"
                >
                    Create eval
                </LemonButton>
            </HomeSectionMessage>
        )
    }
    if (state === 'no_results') {
        return <HomeSectionMessage text="No eval results in this range" />
    }
    return (
        <div className="flex flex-col gap-1">
            {evaluations.map((evaluation) => (
                <EvalRow key={evaluation.id} row={evaluation} {...rowProps} />
            ))}
        </div>
    )
}

export function EvalsToInspectSection({ viewAllHref, ...bodyProps }: EvalsToInspectSectionProps): JSX.Element {
    return (
        <HomeSection
            title="Evals to inspect"
            viewAllHref={viewAllHref}
            // pinned: data-attrs feed autocapture; dashboards and tests find the link and the section by these values
            viewAllDataAttr="home-evals-view-all"
            data-attr="home-section-evals"
        >
            <Body {...bodyProps} />
        </HomeSection>
    )
}
