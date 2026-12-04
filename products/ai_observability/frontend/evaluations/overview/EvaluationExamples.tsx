import { LemonTag, type LemonTagType } from '@posthog/lemon-ui'

import { humanFriendlyNumber } from 'lib/utils/numbers'
import { capitalizeFirstLetter } from 'lib/utils/strings'

import type { EvaluationResultApi, EvaluationRunApi } from '../../generated/api.schemas'
import { TraceSampleRow } from '../components/TraceSampleRow'
import type { EvaluationExample, ExampleOutcome } from './evaluationResultDrawerLogic'

const OUTCOME_TAGS: Record<Exclude<ExampleOutcome, null>, { label: string; type: LemonTagType }> = {
    passed: { label: 'Passed', type: 'success' },
    failed: { label: 'Failed', type: 'danger' },
    not_applicable: { label: 'N/A', type: 'muted' },
}

/** What a run returned, so a low score or an unwanted label stands out from the rest. */
function runValue(run: EvaluationRunApi, row: EvaluationResultApi): string | null {
    if (run.score !== null) {
        return `Score ${humanFriendlyNumber(run.score, 2)}`
    }
    if (run.sentiment) {
        return capitalizeFirstLetter(run.sentiment)
    }
    if (run.categories.length > 0) {
        const labels = new Map(
            row.summary.kind === 'categories' ? row.summary.categories.map(({ key, label }) => [key, label]) : []
        )
        return run.categories.map((key) => labels.get(key) ?? key).join(', ')
    }
    return null
}

/** Recent runs as rows with the trace each one graded. A row opens its trace. */
export function EvaluationExamples({
    row,
    examples,
    onOpen,
}: {
    row: EvaluationResultApi
    examples: EvaluationExample[]
    onOpen: (example: EvaluationExample) => void
}): JSX.Element {
    if (examples.length === 0) {
        return <div className="text-sm text-secondary">No runs in this range.</div>
    }
    return (
        <div className="-mx-3 -mb-3 divide-y divide-primary border-t border-primary">
            {examples.map((example, index) => {
                const outcome = example.outcome ? OUTCOME_TAGS[example.outcome] : null
                const value = runValue(example.run, row)
                return (
                    <TraceSampleRow
                        key={`${example.run.timestamp}-${index}`}
                        sample={example.sample}
                        timestamp={example.run.timestamp}
                        tag={
                            outcome || value ? (
                                <span className="flex gap-1">
                                    {outcome && (
                                        <LemonTag type={outcome.type} size="small">
                                            {outcome.label}
                                        </LemonTag>
                                    )}
                                    {value && (
                                        <LemonTag type="muted" size="small">
                                            {value}
                                        </LemonTag>
                                    )}
                                </span>
                            ) : undefined
                        }
                        note={example.run.reasoning ?? 'No reasoning was recorded for this result.'}
                        onOpen={example.run.traceId ? () => onOpen(example) : null}
                        data-attr="evaluation-overview-drawer-trace"
                    />
                )
            })}
        </div>
    )
}
