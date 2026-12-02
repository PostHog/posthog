import { IngestionWarningsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { parseJSON } from '~/common/utils/json-parse'
import { emitIngestionWarning } from '~/ingestion/common/ingestion-warnings'
import { ok } from '~/ingestion/framework/results'
import { ProcessingStep } from '~/ingestion/framework/steps'
import { ValueMatcher } from '~/types'

/** Set by capture-apm-metrics on the batch that follows a flag. Capture cannot resolve the team, so it cannot warn. */
export const FLAGGED_LABELS_HEADER = 'flagged_labels'

const MAX_FLAGS = 20
const MAX_NAME_LENGTH = 200

export type FlaggedLabel = {
    metric: string
    scope: string
    key: string
    distinctValues: number
}

/** The header is sender-adjacent input, so anything that is not a well-formed flag is skipped. */
export function parseFlaggedLabels(header: string | undefined): FlaggedLabel[] {
    if (!header) {
        return []
    }
    let parsed: unknown
    try {
        parsed = parseJSON(header)
    } catch {
        return []
    }
    if (!Array.isArray(parsed)) {
        return []
    }
    const flags: FlaggedLabel[] = []
    for (const entry of parsed.slice(0, MAX_FLAGS)) {
        const { metric, scope, key, distinct_values: distinctValues } = (entry ?? {}) as Record<string, unknown>
        if (
            typeof metric === 'string' &&
            typeof key === 'string' &&
            (scope === 'attribute' || scope === 'resource') &&
            typeof distinctValues === 'number' &&
            Number.isFinite(distinctValues)
        ) {
            flags.push({
                metric: metric.slice(0, MAX_NAME_LENGTH),
                scope,
                key: key.slice(0, MAX_NAME_LENGTH),
                distinctValues,
            })
        }
    }
    return flags
}

export function createEmitFlaggedLabelsStep<T extends { teamId: number; kafkaHeaders: Record<string, string> }>(
    outputs: IngestionOutputs<IngestionWarningsOutput>,
    isEnabled: ValueMatcher<number>
): ProcessingStep<T, T> {
    return function emitFlaggedLabelsStep(input) {
        if (!isEnabled(input.teamId)) {
            return Promise.resolve(ok(input))
        }
        const emitted = parseFlaggedLabels(input.kafkaHeaders[FLAGGED_LABELS_HEADER]).map((flag) =>
            emitIngestionWarning(outputs, input.teamId, {
                type: 'metric_label_high_cardinality',
                source: 'capture-apm-metrics',
                pipelineStep: 'emitFlaggedLabelsStep',
                // Every capture pod flags on its own, so one label reaches this consumer many times.
                key: `${flag.metric}:${flag.scope}:${flag.key}`,
                details: flag,
            })
        )
        return Promise.resolve(ok(input, emitted))
    }
}
