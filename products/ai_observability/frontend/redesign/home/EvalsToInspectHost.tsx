import { useActions, useValues } from 'kea'

import { urls } from 'scenes/urls'

import { ATTENTION_LABELS, compactHeadline } from '../../evaluations/overview/evaluationOverviewDisplay'
import { OVERVIEW_MAX_DAYS } from '../../evaluations/overview/evaluationPeriod'
import { EvaluationResultChange } from '../../evaluations/overview/EvaluationResultChange'
import { EvaluationResultMiniChart } from '../../evaluations/overview/EvaluationResultMiniChart'
import { EvalsToInspectSection, type EvalsToInspectSectionProps } from './components/EvalsToInspectSection'
import { homeEvalsLogic } from './homeEvalsLogic'

export const EVALS_PAGE_PIECES: Pick<
    EvalsToInspectSectionProps,
    'renderChange' | 'renderTrend' | 'formatHeadline' | 'attentionLabels' | 'maxDays'
> = {
    renderChange: (row) => <EvaluationResultChange row={row} />,
    // As on the evals page, a row with nothing graded has no line to draw.
    renderTrend: (row, buckets) =>
        row.gradedCount > 0 ? <EvaluationResultMiniChart row={row} buckets={buckets} /> : null,
    formatHeadline: compactHeadline,
    attentionLabels: ATTENTION_LABELS,
    maxDays: OVERVIEW_MAX_DAYS,
}

export function EvalsToInspectHost(): JSX.Element {
    const { overview, overviewLoading, toInspect, sectionState, viewAllHref, rowHref } = useValues(homeEvalsLogic)
    const { loadEvalsToInspect } = useActions(homeEvalsLogic)

    return (
        <EvalsToInspectSection
            evaluations={overview ? toInspect : null}
            buckets={overview?.buckets ?? []}
            loading={overviewLoading}
            state={sectionState}
            onRetry={loadEvalsToInspect}
            viewAllHref={viewAllHref}
            createHref={urls.aiObservabilityEvaluationTemplates()}
            docsUrl="https://posthog.com/docs/ai-evals/evaluations"
            rowHref={rowHref}
            {...EVALS_PAGE_PIECES}
        />
    )
}
