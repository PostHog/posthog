import {
    AIObservabilityInstrumentationCheckEnumApi,
    InstrumentationCheckStatusEnumApi,
    LatestClusterRunStatusApi,
    TraceMetricBucketSizeApi,
    TraceMetricChangeToneApi,
    TraceMetricChangeUnitApi,
    TraceMetricKeyApi,
    TraceMetricStatusApi,
    type ClusterRunSummaryApi,
    type EvaluationResultApi,
    type EvaluationsOverviewApi,
    type InstrumentationCheckApi,
    type InstrumentationChecklistApi,
    type LatestClusterRunApi,
    type TraceMetricsApi,
    type TraceListApi,
    type TraceMetricTileApi,
} from '../../generated/api.schemas'
import { makeTraceListItem } from '../traces/testFixtures'

const DAYS = 7
const DOCS_URL = 'https://posthog.com/docs/ai-observability'

function trend(base: number, step: number): number[] {
    return Array.from({ length: DAYS }, (_, index) => base + step * index + (index % 2) * step)
}

export const RANGE_TOO_LONG_DETAIL = 'This range is too long to compute. Try a shorter one.'

type TileWithoutSeries = Omit<TraceMetricTileApi, 'series' | 'detail' | 'latencyQuantiles' | 'insightQuery'>

const OK_TILES: TileWithoutSeries[] = [
    {
        key: TraceMetricKeyApi.Cost,
        label: 'Cost',
        value: 1204,
        previous: 1075,
        change: 12,
        changeUnit: TraceMetricChangeUnitApi.Percent,
        changeTone: TraceMetricChangeToneApi.Neutral,
        status: TraceMetricStatusApi.Ok,
        docsUrl: null,
        setupLabel: null,
    },
    {
        key: TraceMetricKeyApi.Users,
        label: 'Users',
        value: 3410,
        previous: 3279,
        change: 4,
        changeUnit: TraceMetricChangeUnitApi.Percent,
        changeTone: TraceMetricChangeToneApi.Neutral,
        status: TraceMetricStatusApi.Ok,
        docsUrl: null,
        setupLabel: null,
    },
    {
        key: TraceMetricKeyApi.Sessions,
        label: 'Sessions',
        value: 8120,
        previous: 8300,
        change: -2.2,
        changeUnit: TraceMetricChangeUnitApi.Percent,
        changeTone: TraceMetricChangeToneApi.Neutral,
        status: TraceMetricStatusApi.Ok,
        docsUrl: null,
        setupLabel: null,
    },
    {
        key: TraceMetricKeyApi.Traces,
        label: 'Traces',
        value: 52118,
        previous: 47810,
        change: 9,
        changeUnit: TraceMetricChangeUnitApi.Percent,
        changeTone: TraceMetricChangeToneApi.Neutral,
        status: TraceMetricStatusApi.Ok,
        docsUrl: null,
        setupLabel: null,
    },
    {
        key: TraceMetricKeyApi.ErrorRate,
        label: 'Error rate',
        value: 0.022,
        previous: 0.018,
        change: 0.4,
        changeUnit: TraceMetricChangeUnitApi.Points,
        changeTone: TraceMetricChangeToneApi.Bad,
        status: TraceMetricStatusApi.Ok,
        docsUrl: null,
        setupLabel: null,
    },
    {
        key: TraceMetricKeyApi.P95Latency,
        label: 'p95 latency',
        value: 4.2,
        previous: 4.5,
        change: -0.3,
        changeUnit: TraceMetricChangeUnitApi.Seconds,
        changeTone: TraceMetricChangeToneApi.Good,
        status: TraceMetricStatusApi.Ok,
        docsUrl: null,
        setupLabel: null,
    },
]

const SERIES: Record<TraceMetricKeyApi, number[]> = {
    [TraceMetricKeyApi.Cost]: trend(120, 25),
    [TraceMetricKeyApi.Users]: trend(400, 40),
    [TraceMetricKeyApi.Sessions]: trend(1000, 60),
    [TraceMetricKeyApi.Traces]: trend(6000, 500),
    [TraceMetricKeyApi.ErrorRate]: trend(0.014, 0.001),
    [TraceMetricKeyApi.P95Latency]: trend(3.6, 0.2),
}

const DETAILS: Record<TraceMetricKeyApi, string | null> = {
    [TraceMetricKeyApi.Cost]: 'Spend across all models',
    [TraceMetricKeyApi.Users]: 'Identified people with at least one trace',
    [TraceMetricKeyApi.Sessions]: '6.4 traces per session',
    [TraceMetricKeyApi.Traces]: '7,445 per day on average',
    [TraceMetricKeyApi.ErrorRate]: '1,147 errored traces',
    [TraceMetricKeyApi.P95Latency]: null,
}

function metricsOf(tiles: TileWithoutSeries[]): TraceMetricsApi {
    return {
        dateFrom: '2026-11-12T00:00:00Z',
        dateTo: '2026-11-19T00:00:00Z',
        previousDateFrom: '2026-11-05T00:00:00Z',
        previousDateTo: '2026-11-12T00:00:00Z',
        bucketSize: TraceMetricBucketSizeApi.Day,
        bucketStarts: Array.from(
            { length: DAYS },
            (_, index) => `2026-11-${String(12 + index).padStart(2, '0')}T00:00:00Z`
        ),
        lastBucketPartial: false,
        tiles: tiles.map((tile) => ({
            ...tile,
            detail: DETAILS[tile.key],
            latencyQuantiles: tile.key === TraceMetricKeyApi.P95Latency ? { p50Seconds: 1.4, p99Seconds: 8.9 } : null,
            series: SERIES[tile.key],
            insightQuery: `SELECT toStartOfDay(now()) AS bucket, 0 AS value -- ${tile.key}`,
        })),
    }
}

export const METRICS: TraceMetricsApi = metricsOf(OK_TILES)

const SETUP_GUIDES: Partial<Record<TraceMetricKeyApi, Pick<TraceMetricTileApi, 'docsUrl' | 'setupLabel'>>> = {
    [TraceMetricKeyApi.Cost]: { setupLabel: 'Track costs', docsUrl: `${DOCS_URL}/calculating-costs` },
    [TraceMetricKeyApi.Users]: { setupLabel: 'Identify users', docsUrl: `${DOCS_URL}/installation` },
    [TraceMetricKeyApi.Sessions]: { setupLabel: 'Add session IDs', docsUrl: `${DOCS_URL}/sessions` },
    [TraceMetricKeyApi.P95Latency]: { setupLabel: 'Capture latency', docsUrl: `${DOCS_URL}/installation` },
}

export const METRICS_NOT_SET_UP: TraceMetricsApi = metricsOf(
    OK_TILES.map((tile) => {
        const guide = SETUP_GUIDES[tile.key]
        return guide
            ? {
                  ...tile,
                  value: null,
                  previous: null,
                  change: null,
                  changeTone: TraceMetricChangeToneApi.Neutral,
                  status: TraceMetricStatusApi.NotSetUp,
                  ...guide,
              }
            : tile
    })
)

export const TILE_LINKS: Partial<Record<TraceMetricKeyApi, string>> = {
    [TraceMetricKeyApi.Traces]: '/ai-observability/traces',
    [TraceMetricKeyApi.ErrorRate]: '/ai-observability/errors',
}

const CHECKLIST_DOCS_URL = 'https://posthog.com/docs/ai-observability/installation'

function check(
    key: AIObservabilityInstrumentationCheckEnumApi,
    title: string,
    status: InstrumentationCheckStatusEnumApi,
    detail: string
): InstrumentationCheckApi {
    return { key, status, title, detail, docs_url: CHECKLIST_DOCS_URL, stats: {} }
}

const { Sessions, ToolCalls, UserIdentity, TraceStructure } = AIObservabilityInstrumentationCheckEnumApi
const { Ok, Warning, Pending, Dismissed } = InstrumentationCheckStatusEnumApi

export const CHECKLIST_ALL_OK: InstrumentationChecklistApi = {
    window_days: 30,
    agent_prompt: null,
    passing: 4,
    total: 4,
    checks: [
        check(Sessions, 'Sessions', Ok, 'Generations carry a session id.'),
        check(ToolCalls, 'Tool calls', Ok, 'Tool calls appear in traces.'),
        check(UserIdentity, 'User identity', Ok, 'Generations carry a distinct id.'),
        check(TraceStructure, 'Trace structure', Ok, 'Spans nest under their traces.'),
    ],
}

export const CHECKLIST_WARNING: InstrumentationChecklistApi = {
    window_days: 30,
    agent_prompt: 'Add a session id to every generation. Docs: https://posthog.com/docs/ai-observability/installation',
    passing: 3,
    total: 4,
    checks: [
        check(Sessions, 'Sessions', Warning, 'No generations carry a session id. Send $ai_session_id.'),
        check(ToolCalls, 'Tool calls', Ok, 'Tool calls appear in traces.'),
        check(UserIdentity, 'User identity', Dismissed, 'Marked as not applicable.'),
        check(TraceStructure, 'Trace structure', Ok, 'Spans nest under their traces.'),
    ],
}

export const CHECKLIST_PENDING: InstrumentationChecklistApi = {
    window_days: 30,
    agent_prompt: null,
    passing: 3,
    total: 4,
    checks: [
        check(Sessions, 'Sessions', Pending, 'Not enough generations to grade yet.'),
        check(ToolCalls, 'Tool calls', Ok, 'Tool calls appear in traces.'),
        check(UserIdentity, 'User identity', Dismissed, 'Marked as not applicable.'),
        check(TraceStructure, 'Trace structure', Ok, 'Spans nest under their traces.'),
    ],
}

export const TO_REVIEW_PAGE: TraceListApi = {
    items: [
        makeTraceListItem({
            id: 'review-1',
            name: 'answer-billing-question',
            createdAt: '2026-11-18T22:40:00Z',
            hasError: true,
            errorCount: 1,
        }),
        makeTraceListItem({
            id: 'review-2',
            name: 'plan-weekend-trip',
            createdAt: '2026-11-18T21:05:00Z',
            hasError: true,
            errorCount: 1,
            totals: { ...makeTraceListItem().totals, latencyMs: 24800, costUsd: 0.21 },
        }),
    ],
    counts: null,
    nextCursor: null,
}

const EVAL_BUCKETS = Array.from({ length: DAYS }, (_, index) => `2026-11-${String(12 + index).padStart(2, '0')}`)

export function makeEvalResult(overrides: Partial<EvaluationResultApi> = {}): EvaluationResultApi {
    return {
        id: 'eval-1',
        name: 'Answer is grounded',
        directoryName: null,
        evaluationType: 'llm_judge',
        outputType: 'boolean',
        enabled: true,
        statusReason: null,
        createdBy: null,
        gradedCount: 240,
        previousGradedCount: 210,
        notApplicableCount: 0,
        skippedCount: 0,
        lastRunAt: '2026-11-18T22:00:00Z',
        summary: { kind: 'pass_rate', passed: 204, failed: 36, previous: null, score: null },
        trend: { values: [88, 87, 86, 85, 86, 84, 85], volume: [30, 34, 36, 32, 35, 38, 35] },
        change: { value: -3.2, unit: 'pp', subject: null },
        lowEvidence: false,
        attentionReasons: [],
        bucketStatus: [],
        trackedCategory: null,
        urgencyRank: 0,
        ...overrides,
    }
}

export function makeEvalsOverview(evaluations: EvaluationResultApi[]): EvaluationsOverviewApi {
    return {
        start: '2026-11-12T00:00:00Z',
        end: '2026-11-19T00:00:00Z',
        previousStart: '2026-11-05T00:00:00Z',
        previousEnd: '2026-11-12T00:00:00Z',
        interval: 'day',
        buckets: EVAL_BUCKETS,
        evaluations,
        totals: {
            graded: evaluations.reduce((sum, row) => sum + row.gradedCount, 0),
            gradedComparison: null,
            gradedTrend: [],
            sentiment: null,
        },
        passRateOverview: { entries: [], median: null, medianComparison: null },
        attentionCounts: {
            needsAttention: evaluations.filter((row) => row.attentionReasons.length > 0).length,
            errored: evaluations.filter((row) => row.attentionReasons.includes('errored')).length,
            silent: evaluations.filter((row) => row.attentionReasons.includes('silent')).length,
            worse: evaluations.filter((row) => row.attentionReasons.includes('worse')).length,
        },
    }
}

export const EVALS_OVERVIEW: EvaluationsOverviewApi = makeEvalsOverview([
    makeEvalResult({
        id: 'eval-tone',
        name: 'Tone stays polite',
        attentionReasons: ['worse'],
        summary: { kind: 'pass_rate', passed: 171, failed: 69, previous: null, score: null },
        trend: { values: [82, 80, 77, 75, 73, 72, 71], volume: [30, 34, 36, 32, 35, 38, 35] },
        change: { value: -11.4, unit: 'pp', subject: null },
        urgencyRank: 1,
    }),
    makeEvalResult({
        id: 'eval-sql',
        name: 'Generated SQL runs',
        enabled: true,
        attentionReasons: ['errored'],
        statusReason: 'provider_key_invalid',
        gradedCount: 0,
        previousGradedCount: 120,
        summary: { kind: 'pass_rate', passed: 0, failed: 0, previous: null, score: null },
        trend: { values: [null, null, null, null, null, null, null], volume: [0, 0, 0, 0, 0, 0, 0] },
        change: null,
        urgencyRank: 0,
    }),
    makeEvalResult({ id: 'eval-grounded', name: 'Answer is grounded', urgencyRank: 3 }),
    makeEvalResult({
        id: 'eval-helpful',
        name: 'Helpfulness',
        outputType: 'numeric',
        summary: { kind: 'score', score: { mean: 7.4, scale: { min: 0, max: 10 } }, previousMean: 7.1 },
        trend: { values: [7.1, 7.2, 7.3, 7.2, 7.5, 7.4, 7.6], volume: [30, 34, 36, 32, 35, 38, 35] },
        change: { value: 0.3, unit: 'points', subject: null },
        urgencyRank: 4,
    }),
    makeEvalResult({
        id: 'eval-sentiment',
        name: 'User sentiment',
        outputType: 'sentiment',
        summary: { kind: 'sentiment', positive: 120, neutral: 80, negative: 40, previousNegativeShare: 12 },
        trend: { values: [14, 15, 16, 17, 16, 17, 17], volume: [30, 34, 36, 32, 35, 38, 35] },
        change: { value: 4.7, unit: 'pp', subject: null },
        attentionReasons: ['worse'],
        urgencyRank: 2,
    }),
    makeEvalResult({ id: 'eval-paused', name: 'Cites a source', enabled: false, urgencyRank: 5 }),
])

export const CLUSTER_RUN: ClusterRunSummaryApi = {
    id: 'run-2026-11-30',
    jobName: 'Default - traces',
    ranAt: '2026-11-30T03:12:00Z',
    windowStart: '2026-11-23T03:00:00Z',
    windowEnd: '2026-11-30T03:00:00Z',
    windowDays: 7,
    itemsAnalysed: 4000,
    clusters: [
        { id: 3, title: 'Refund and billing questions', size: 1120, share: 0.28 },
        { id: 0, title: 'Password reset help', size: 760, share: 0.19 },
        { id: 5, title: 'Generating SQL from a question', size: 480, share: 0.12 },
        { id: 1, title: 'Summarizing long documents', size: 200, share: 0.05 },
    ],
}

export const LATEST_CLUSTER_RUN: LatestClusterRunApi = { status: LatestClusterRunStatusApi.Ok, run: CLUSTER_RUN }

export const LATEST_CLUSTER_RUN_NO_TOPICS: LatestClusterRunApi = {
    status: LatestClusterRunStatusApi.Ok,
    run: { ...CLUSTER_RUN, clusters: [] },
}

export const LATEST_CLUSTER_RUN_NOT_SET_UP: LatestClusterRunApi = {
    status: LatestClusterRunStatusApi.NotSetUp,
    run: null,
}

export const LATEST_CLUSTER_RUN_NONE: LatestClusterRunApi = { status: LatestClusterRunStatusApi.NoRun, run: null }
