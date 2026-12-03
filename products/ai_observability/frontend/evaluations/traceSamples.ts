import { aiObservabilityTracesPeopleCreate, aiObservabilityTracesPreviewsCreate } from '../generated/api'
import type { TracePersonApi, TracePreviewApi } from '../generated/api.schemas'
import {
    aiObservabilityTracesPeopleCreateBodyTraceIdsMax,
    aiObservabilityTracesPreviewsCreateBodyTraceIdsMax,
} from '../generated/api.zod'

/** What a trace asked, what it answered and who it ran for, for example rows. */
export interface TraceSample {
    preview: TracePreviewApi | null
    person: TracePersonApi | null
}

const MAX_TRACES = Math.min(
    aiObservabilityTracesPreviewsCreateBodyTraceIdsMax,
    aiObservabilityTracesPeopleCreateBodyTraceIdsMax
)

/** Reads previews and people for the traces. Null when either read fails, so a caller can read them again later. */
export async function fetchTraceSamples(
    projectId: string,
    traceIds: string[],
    bounds: { earliest: string; latest: string }
): Promise<Record<string, TraceSample> | null> {
    const ids = [...new Set(traceIds)].slice(0, MAX_TRACES)
    if (ids.length === 0) {
        return {}
    }
    const reads = await Promise.all([
        aiObservabilityTracesPreviewsCreate(projectId, { trace_ids: ids }),
        aiObservabilityTracesPeopleCreate(projectId, {
            trace_ids: ids,
            earliest_created_at: bounds.earliest,
            latest_created_at: bounds.latest,
        }),
    ]).catch(() => null)
    if (!reads) {
        return null
    }
    const [{ items: previews }, { items: people }] = reads
    const previewById = new Map(previews.map((preview) => [preview.traceId, preview]))
    const personById = new Map(people.map((item) => [item.traceId, item.person]))
    return Object.fromEntries(
        ids.map((id) => [id, { preview: previewById.get(id) ?? null, person: personById.get(id) ?? null }])
    )
}
