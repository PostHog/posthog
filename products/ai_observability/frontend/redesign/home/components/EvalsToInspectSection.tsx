import { ReactNode } from 'react'

import { LemonTag, Link } from '@posthog/lemon-ui'

import { humanFriendlyNumber } from 'lib/utils/numbers'

import type { AttentionReasonsEnumApi, EvaluationResultApi } from '../../../generated/api.schemas'
import { SetupState } from '../../shared/components/SetupState'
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
    docsUrl: string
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

const EXAMPLE_BUCKETS = ['1', '2', '3', '4', '5', '6', '7']

function exampleEval(
    id: string,
    name: string,
    values: number[],
    change: number,
    attentionReasons: AttentionReasonsEnumApi[]
): EvaluationResultApi {
    return {
        id,
        name,
        directoryName: null,
        evaluationType: 'llm_judge',
        outputType: 'boolean',
        enabled: true,
        statusReason: null,
        createdBy: null,
        gradedCount: 1240,
        previousGradedCount: 1180,
        notApplicableCount: 0,
        skippedCount: 0,
        lastRunAt: null,
        summary: {
            kind: 'pass_rate',
            passed: values[values.length - 1] * 10,
            failed: (100 - values[values.length - 1]) * 10,
            previous: null,
            score: null,
        },
        trend: { values, volume: values.map(() => 180) },
        change: { value: change, unit: 'pp', subject: null },
        lowEvidence: false,
        attentionReasons,
        bucketStatus: [],
        trackedCategory: null,
        urgencyRank: 0,
    }
}

const EXAMPLE_EVALS: EvaluationResultApi[] = [
    exampleEval('example-plans', 'Recommends a real Hedgebox plan', [88, 87, 86, 84, 83, 82, 81], -6.2, ['worse']),
    exampleEval('example-json', 'Tool calls are valid JSON', [97, 97, 96, 96, 95, 95, 94], -3.1, ['worse']),
    exampleEval('example-on-topic', 'Answers stay about Hedgebox', [94, 95, 95, 96, 96, 97, 97], 2.4, []),
]

function EvalRow({
    row,
    buckets,
    href,
    renderChange,
    renderTrend,
    formatHeadline,
    attentionLabels,
}: Pick<
    EvalsToInspectSectionProps,
    'buckets' | 'renderChange' | 'renderTrend' | 'formatHeadline' | 'attentionLabels'
> & {
    row: EvaluationResultApi
    /** Null for an example row, which links nowhere and carries no data-attr. */
    href: string | null
}): JSX.Element {
    const content = (
        <>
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
        </>
    )
    if (href === null) {
        return <div className="flex min-w-0 items-center gap-3 p-1">{content}</div>
    }
    return (
        <Link
            to={href}
            subtle
            className="flex min-w-0 items-center gap-3 rounded p-1 hover:bg-surface-secondary"
            // pinned: data-attrs feed autocapture; dashboards and tests find the row by this value
            data-attr="home-eval-row"
        >
            {content}
        </Link>
    )
}

function Body({
    evaluations,
    loading,
    state,
    onRetry,
    createHref,
    docsUrl,
    maxDays,
    rowHref,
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
            <SetupState
                title="Track the quality of your AI's answers"
                description="Evals grade your traces as they come in. Create one to see which of your evals change the most."
                primaryAction={{
                    label: 'Create eval',
                    to: createHref,
                    // pinned: data-attrs feed autocapture; dashboards find the create button by this value
                    'data-attr': 'home-evals-create',
                }}
                secondaryAction={{
                    label: 'Learn more',
                    to: docsUrl,
                    targetBlank: true,
                    'data-attr': 'home-evals-learn-more',
                }}
                example={
                    <div className="flex flex-col gap-1">
                        {EXAMPLE_EVALS.map((evaluation) => (
                            <EvalRow
                                key={evaluation.id}
                                row={evaluation}
                                href={null}
                                {...rowProps}
                                buckets={EXAMPLE_BUCKETS}
                            />
                        ))}
                    </div>
                }
            />
        )
    }
    if (state === 'no_results') {
        return <HomeSectionMessage text="No eval results in this range" />
    }
    return (
        <div className="flex flex-col gap-1">
            {evaluations.map((evaluation) => (
                <EvalRow key={evaluation.id} row={evaluation} href={rowHref(evaluation.id)} {...rowProps} />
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
