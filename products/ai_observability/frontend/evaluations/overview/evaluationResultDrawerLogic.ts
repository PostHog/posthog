import { MakeLogicType, actions, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'

import { dayjs } from 'lib/dayjs'

import { evaluationsRunsRetrieve, evaluationsScoreDistributionRetrieve } from '../../generated/api'
import type {
    EvaluationResultApi,
    EvaluationRunApi,
    EvaluationRunApiOutcome,
    EvaluationsOverviewApi,
    EvaluationsRunsRetrieveOutcome,
    ScoreHistogramApi,
} from '../../generated/api.schemas'
import type { TraceDrawerListId } from '../../redesign/trace/traceDrawerLists'
import { REPORT_RUN_PARAM } from '../evaluationReportDrawerLogic'
import { type TraceSample, fetchTraceSamples } from '../traceSamples'
import {
    type OverviewFailure,
    type OverviewRequest,
    evaluationsOverviewLogic,
    failureOf,
} from './evaluationsOverviewLogic'

export const EVALUATION_OVERVIEW_TRACES: TraceDrawerListId = 'evaluation-overview'

/** How long the pointer rests on a row name before its details are read. */
const PREFETCH_DELAY_MS = 75
const EXAMPLES_PER_OUTCOME = 3

export type ExampleOutcome = EvaluationRunApiOutcome

/** A recent run with the trace it graded. Outcome is null for runs without a passing rule, such as scores. */
export interface EvaluationExample {
    run: EvaluationRunApi
    outcome: ExampleOutcome
    sample: TraceSample | null
}

/** Each part is null when it was not read: examples on the evaluation page, the histogram without a score scale. */
export interface EvaluationDetails {
    examples: EvaluationExample[] | null
    scoreDistribution: ScoreHistogramApi | null
}

export type DetailsTrigger = 'open' | 'prefetch'
export type BackfillHintSource = 'drawer' | 'compare_chart'
export type DetailsLoad =
    | { status: 'loading' }
    | { status: 'ready'; details: EvaluationDetails }
    | { status: 'error'; failure: OverviewFailure }

/** The newest runs of each outcome, newest first, so the examples show how passing, failing and N/A runs differ. */
async function fetchExamples(
    projectId: string,
    row: EvaluationResultApi,
    params: { date_from?: string; date_to?: string; refresh?: boolean }
): Promise<EvaluationExample[]> {
    const read = async (outcome: EvaluationsRunsRetrieveOutcome | null, limit: number): Promise<EvaluationExample[]> =>
        (
            await evaluationsRunsRetrieve(projectId, row.id, { ...params, ...(outcome ? { outcome } : {}), limit })
        ).results.map((run) => ({
            run,
            outcome: run.outcome,
            sample: null,
        }))
    // An outcome filter needs a passing rule, so other evaluations read their newest graded runs instead.
    const reads =
        row.summary.kind === 'pass_rate'
            ? [read('passed', EXAMPLES_PER_OUTCOME), read('failed', EXAMPLES_PER_OUTCOME)]
            : [read(null, EXAMPLES_PER_OUTCOME * 2)]
    if (row.notApplicableCount > 0) {
        reads.push(read('not_applicable', EXAMPLES_PER_OUTCOME))
    }
    const examples = (await Promise.all(reads)).flat().sort((a, b) => b.run.timestamp.localeCompare(a.run.timestamp))
    const traceIds = examples.flatMap(({ run }) => (run.traceId ? [run.traceId] : []))
    if (traceIds.length === 0) {
        return examples
    }
    // A run is recorded after its trace, so the oldest trace can start before the oldest run.
    const samples = await fetchTraceSamples(projectId, traceIds, {
        earliest: dayjs(examples[examples.length - 1].run.timestamp)
            .subtract(1, 'day')
            .toISOString(),
        latest: dayjs(examples[0].run.timestamp).toISOString(),
    })
    return examples.map((example) => ({
        ...example,
        sample: example.run.traceId ? (samples?.[example.run.traceId] ?? null) : null,
    }))
}

/** Reads the examples and the score spread a row's cards show. The score endpoint rejects an evaluation without a
 * score scale, so the row decides whether to read it. */
export async function fetchEvaluationDetails(
    projectId: string,
    row: EvaluationResultApi,
    params: { date_from?: string; date_to?: string; refresh?: boolean },
    { examples = true }: { examples?: boolean } = {}
): Promise<DetailsLoad> {
    const { summary } = row
    const scale = 'score' in summary ? summary.score?.scale : null
    return await Promise.all([
        examples ? fetchExamples(projectId, row, params) : null,
        scale && scale.min < scale.max ? evaluationsScoreDistributionRetrieve(projectId, row.id, params) : null,
    ]).then(
        ([examples, scoreDistribution]): DetailsLoad => ({
            status: 'ready',
            details: { examples, scoreDistribution },
        }),
        (error: unknown): DetailsLoad => ({ status: 'error', failure: failureOf(error) })
    )
}

function dropReportRun(): void {
    const { location, searchParams, hashParams } = router.values
    if (REPORT_RUN_PARAM in searchParams) {
        const { [REPORT_RUN_PARAM]: _, ...rest } = searchParams
        router.actions.replace(location.pathname, rest, hashParams)
    }
}

function detailsKey(evaluationId: string, request: OverviewRequest): string {
    return `${evaluationId}/${request.params.date_from}/${request.params.date_to}`
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface evaluationResultDrawerLogicValues {
    currentTeamId: number | null // evaluationsOverviewLogic
    request: OverviewRequest // evaluationsOverviewLogic
    rowsById: Map<string, EvaluationResultApi> // evaluationsOverviewLogic
    details: Record<string, DetailsLoad>
    openDetails: DetailsLoad | null
    openEvaluationId: string | null
    openRow: EvaluationResultApi | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface evaluationResultDrawerLogicActions {
    loadOverviewSuccess: (
        overview: EvaluationsOverviewApi | null,
        payload?: void | undefined
    ) => {
        overview: EvaluationsOverviewApi | null
        payload?: void | undefined
    } // evaluationsOverviewLogic
    reloadOverview: () => {
        value: true
    } // evaluationsOverviewLogic
    closeDrawer: () => {
        value: true
    }
    detailsLoaded: (
        key: string,
        load: DetailsLoad
    ) => {
        key: string
        load: DetailsLoad
    }
    detailsRequested: (
        key: string,
        evaluationId: string
    ) => {
        evaluationId: string
        key: string
    }
    loadDetails: (
        evaluationId: string,
        trigger: DetailsTrigger
    ) => {
        evaluationId: string
        trigger: DetailsTrigger
    }
    openDrawer: (evaluationId: string) => {
        evaluationId: string
    }
    prefetchDetails: (evaluationId: string) => {
        evaluationId: string
    }
    resetDetails: () => {
        value: true
    }
    trackBackfillHint: (source: BackfillHintSource) => {
        source: BackfillHintSource
    }
    trackEmptyStateAction: (
        action: string,
        state: string
    ) => {
        action: string
        state: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface evaluationResultDrawerLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        openRow: (
            openEvaluationId: string | null,
            rowsById: Map<string, EvaluationResultApi>
        ) => EvaluationResultApi | null
        openDetails: (
            openEvaluationId: string | null,
            details: Record<string, DetailsLoad>,
            request: OverviewRequest
        ) => DetailsLoad | null
    }
}

export type evaluationResultDrawerLogicType = MakeLogicType<
    evaluationResultDrawerLogicValues,
    evaluationResultDrawerLogicActions,
    Record<string, any>,
    evaluationResultDrawerLogicMeta
>

export const evaluationResultDrawerLogic = kea<evaluationResultDrawerLogicType>([
    path(['products', 'ai_observability', 'frontend', 'evaluations', 'overview', 'evaluationResultDrawerLogic']),
    connect(() => ({
        values: [evaluationsOverviewLogic, ['request', 'currentTeamId', 'rowsById']],
        actions: [evaluationsOverviewLogic, ['loadOverviewSuccess', 'reloadOverview']],
    })),
    actions({
        openDrawer: (evaluationId: string) => ({ evaluationId }),
        closeDrawer: true,
        trackEmptyStateAction: (action: string, state: string) => ({ action, state }),
        trackBackfillHint: (source: BackfillHintSource) => ({ source }),
        prefetchDetails: (evaluationId: string) => ({ evaluationId }),
        loadDetails: (evaluationId: string, trigger: DetailsTrigger) => ({ evaluationId, trigger }),
        detailsRequested: (key: string, evaluationId: string) => ({ key, evaluationId }),
        detailsLoaded: (key: string, load: DetailsLoad) => ({ key, load }),
        resetDetails: true,
    }),
    reducers({
        openEvaluationId: [
            null as string | null,
            {
                openDrawer: (_, { evaluationId }) => evaluationId,
                closeDrawer: () => null,
            },
        ],
        // Keyed by evaluation and period, so reopening a drawer for the same range shows it at once.
        details: [
            {} as Record<string, DetailsLoad>,
            {
                detailsRequested: (state, { key }) => ({ ...state, [key]: { status: 'loading' } }),
                detailsLoaded: (state, { key, load }) => ({ ...state, [key]: load }),
                resetDetails: () => ({}),
            },
        ],
    }),
    selectors({
        openRow: [
            (s) => [s.openEvaluationId, s.rowsById],
            (openEvaluationId: string | null, rowsById: Map<string, EvaluationResultApi>): EvaluationResultApi | null =>
                (openEvaluationId && rowsById.get(openEvaluationId)) || null,
        ],
        openDetails: [
            (s) => [s.openEvaluationId, s.details, s.request],
            (
                openEvaluationId: string | null,
                details: Record<string, DetailsLoad>,
                request: OverviewRequest
            ): DetailsLoad | null =>
                openEvaluationId ? (details[detailsKey(openEvaluationId, request)] ?? null) : null,
        ],
    }),
    // pinned: every analytics event name and property in these listeners, because renaming one breaks dashboards.
    listeners(({ actions, values, cache }) => ({
        // A new period or scope can arrive while the drawer stays open, for example through browser Back. Its rows
        // are current only once the overview loads, which the graded check in `loadDetails` needs.
        loadOverviewSuccess: ({ overview }) => {
            const id = values.openEvaluationId
            if (!id) {
                return
            }
            // A filter or scope that leaves the evaluation out closes it, so clearing the filter doesn't reopen it.
            if (overview && !values.rowsById.has(id)) {
                actions.closeDrawer()
                return
            }
            actions.loadDetails(id, 'open')
        },
        // The report drawer follows the URL, so a report left open would reopen on the next evaluation.
        closeDrawer: () => dropReportRun(),
        // A refresh keeps the period, so the key alone would keep showing details from before it.
        reloadOverview: () => {
            // The backend caches details for a few minutes, so a period read before the refresh skips that cache next.
            cache.refreshKeys = new Set([...(cache.refreshKeys ?? []), ...Object.keys(values.details)])
            // A read still in flight started before the refresh, so its response must not land as current.
            cache.generation = (cache.generation ?? 0) + 1
            actions.resetDetails()
        },
        trackEmptyStateAction: ({ action, state }) => {
            posthog.capture('llma evaluation overview drawer empty action', { action, state })
        },
        trackBackfillHint: ({ source }) => {
            posthog.capture('llma evaluation overview backfill hint clicked', { source })
        },
        openDrawer: ({ evaluationId }) => {
            dropReportRun()
            const row = values.rowsById.get(evaluationId)
            posthog.capture('llma evaluation overview drawer opened', {
                summary_kind: row?.summary.kind,
                prefetched: values.details[detailsKey(evaluationId, values.request)]?.status === 'ready',
            })
            actions.loadDetails(evaluationId, 'open')
        },
        prefetchDetails: async ({ evaluationId }, breakpoint) => {
            // A pointer crossing the table on its way elsewhere moves on before this, and the next row cancels it.
            await breakpoint(PREFETCH_DELAY_MS)
            actions.loadDetails(evaluationId, 'prefetch')
        },
        loadDetails: ({ evaluationId, trigger }) => {
            const key = detailsKey(evaluationId, values.request)
            const current = values.details[key]
            // A failed read retries only when someone opens the drawer.
            if (current && (current.status !== 'error' || trigger === 'prefetch')) {
                return
            }
            // Without its row, for example after a failed refresh, the read would not know which endpoints apply. The next
            // overview that lands loads the open drawer again. Nothing graded shows a notice that needs no details.
            const row = values.rowsById.get(evaluationId)
            if (!row || row.gradedCount === 0) {
                return
            }
            if (trigger === 'prefetch') {
                // Each read holds one of the organization's query slots, so a sweep down the table must not start
                // one read per row it crosses.
                if (cache.prefetchingKey) {
                    return
                }
                cache.prefetchingKey = key
            }
            actions.detailsRequested(key, evaluationId)
        },
        detailsRequested: async ({ key, evaluationId }) => {
            const { date_from, date_to } = values.request.params
            const refresh = cache.refreshKeys?.has(key) === true
            const generation = cache.generation ?? 0
            const row = values.rowsById.get(evaluationId)
            const load: DetailsLoad = row
                ? await fetchEvaluationDetails(String(values.currentTeamId), row, {
                      date_from,
                      date_to,
                      ...(refresh ? { refresh: true } : {}),
                  })
                : { status: 'ready', details: { examples: null, scoreDistribution: null } }
            if (cache.prefetchingKey === key) {
                cache.prefetchingKey = null
            }
            if (generation === (cache.generation ?? 0)) {
                // A failed read keeps the key, so the retry skips the cache too.
                if (load.status === 'ready') {
                    cache.refreshKeys?.delete(key)
                }
                actions.detailsLoaded(key, load)
            }
        },
    })),
])
