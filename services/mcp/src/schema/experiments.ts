import { z } from 'zod'

import type { Schemas } from '@/api/generated'

const ExperimentType = ['web', 'product'] as const

const ExperimentConclusion = ['won', 'lost', 'inconclusive', 'stopped_early', 'invalid'] as const

// The flag's native variant shape (filters.multivariate.variants). This is the source
// of truth for an experiment's variants — the deprecated parameters.feature_flag_variants
// projection just echoes it. looseObject so unknown filter/variant keys survive parsing:
// the exposure query forwards the whole feature_flag object to the backend, so narrowing
// filters here would strip groups/payloads/etc. before the query is sent.
const FeatureFlagVariantSchema = z.looseObject({
    key: z.string(),
    name: z.string().nullish(),
    rollout_percentage: z.number().nullish(),
})

const FeatureFlagFiltersSchema = z.looseObject({
    multivariate: z
        .looseObject({
            variants: z.array(FeatureFlagVariantSchema).nullish(),
        })
        .nullish(),
})

const FeatureFlagSchema = z.object({
    id: z.number(),
    key: z.string(),
    name: z.string(),
    description: z.string().nullish(),
    filters: FeatureFlagFiltersSchema.nullish(),
    active: z.boolean(),
    tags: z.array(z.string()).optional(),
    updated_at: z.string().nullish(),
})

// `kind` and `properties` are optional on write (the backend defaults both), so stored
// configs can lack them. Parsing here is on the read path of the results tool: a schema
// stricter than what the API stores blocks every metric read for that experiment.
const ExperimentEventExposureConfigSchema = z.object({
    kind: z
        .literal('ExperimentEventExposureConfig')
        .nullish()
        .transform(() => 'ExperimentEventExposureConfig' as const),
    event: z.string(),
    properties: z
        .array(z.any())
        .nullish()
        .transform((properties) => properties ?? []),
})

// Action-based exposure: the experiment counts a user as exposed when they match a
// PostHog action (kind 'ActionsNode', identified by numeric `id`) rather than a custom
// event. The backend resolves the action by id, so id + properties round-trip faithfully
// into the ExperimentExposureQuery.
const ExperimentActionExposureConfigSchema = z.object({
    kind: z.literal('ActionsNode'),
    id: z.number(),
    properties: z.array(z.any()).optional(),
})

// The backend runs this config in the customer's warehouse and validates it. The MCP reads none of
// its fields, so looseObject passes the stored config through whole instead of naming fields that
// z.object would strip.
const ExperimentWarehouseNativeExposureConfigSchema = z.looseObject({
    kind: z.literal('ExperimentWarehouseNativeExposureConfig'),
})

const ExperimentActivationConfigSchema = z.union([
    ExperimentEventExposureConfigSchema,
    ExperimentActionExposureConfigSchema,
])

const ExperimentExposureConfigSchema = z.union([
    ExperimentEventExposureConfigSchema,
    ExperimentActionExposureConfigSchema,
    ExperimentWarehouseNativeExposureConfigSchema,
])

const ExperimentExposureCriteriaSchema = z.object({
    filterTestAccounts: z.boolean().optional(),
    // Explicit null is how API clients clear a config, so stored criteria carry it.
    exposure_config: ExperimentExposureConfigSchema.nullish(),
    // Zod 4 z.object strips unknown keys on parse, and getExposures round-trips the stored
    // criteria through this schema, so omitting a field here silently degrades the query.
    activation_config: ExperimentActivationConfigSchema.nullish(),
    multiple_variant_handling: z.enum(['exclude', 'first_seen']).optional(),
})

/**
 * One entry of `experiment.saved_metrics` — a junction row attaching a shared
 * saved metric to an experiment. Mirrors `ExperimentToSavedMetricSerializer` on
 * the backend. Kept loose (looseObject so extra fields survive, nullish on
 * every field) so a malformed row doesn't fail parsing of the whole experiment;
 * `buildMetricEntries` does the strict filtering. Tightening this catches
 * backend field renames at the type boundary instead of silently nulling out
 * shared-row fields.
 */
export const SavedMetricAttachmentSchema = z.looseObject({
    saved_metric: z.number().nullish(),
    name: z.string().nullish(),
    metadata: z
        .looseObject({
            type: z.string().nullish(),
        })
        .nullish(),
    query: z.unknown(),
    effective_query: z.unknown().optional(),
})

export type SavedMetricAttachment = z.infer<typeof SavedMetricAttachmentSchema>

/**
 * Hand-written Experiment schema used by the results tool's API client methods.
 * The codegen tools use Schemas.Experiment from the generated OpenAPI types instead.
 */
export const ExperimentSchema = z.object({
    id: z.number(),
    name: z.string(),
    type: z.enum(ExperimentType).nullish(),
    description: z.string().nullish(),
    feature_flag_key: z.string(),
    feature_flag: FeatureFlagSchema.nullish(),
    exposure_cohort: z.number().nullish(),
    exposure_criteria: ExperimentExposureCriteriaSchema.nullish(),
    metrics: z.array(z.any()).nullish(),
    metrics_secondary: z.array(z.any()).nullish(),
    saved_metrics: z.array(SavedMetricAttachmentSchema).nullish(),
    saved_metrics_ids: z.array(z.any()).nullable(),
    parameters: z
        .object({
            minimum_detectable_effect: z.number().nullish(),
            recommended_running_time: z.number().nullish(),
            recommended_sample_size: z.number().nullish(),
            variant_notes: z.record(z.string(), z.string()).nullish(),
            variant_screenshot_media_ids: z.record(z.string(), z.union([z.string(), z.array(z.string())])).nullish(),
        })
        .nullish(),
    start_date: z.string().nullish(),
    end_date: z.string().nullish(),
    archived: z.boolean(),
    deleted: z.boolean(),
    created_at: z.string(),
    updated_at: z.string(),
    holdout: z.any().nullish(),
    holdout_id: z.number().nullish(),
    stats_config: z.any().optional(),
    scheduling_config: z.any().optional(),
    conclusion: z.enum(ExperimentConclusion).nullish(),
    conclusion_comment: z.string().nullish(),
    primary_metrics_ordered_uuids: z.array(z.string()).nullish(),
    secondary_metrics_ordered_uuids: z.array(z.string()).nullish(),
})

export type Experiment = z.infer<typeof ExperimentSchema>

export const ExperimentExposureQuerySchema = z.object({
    kind: z.literal('ExperimentExposureQuery'),
    experiment_id: z.number(),
    experiment_name: z.string(),
    exposure_criteria: ExperimentExposureCriteriaSchema.nullish(),
    feature_flag: FeatureFlagSchema.optional(),
    start_date: z.string().nullish(),
    end_date: z.string().nullish(),
    holdout: z.any().optional(),
})

export type ExperimentExposureQuery = z.infer<typeof ExperimentExposureQuerySchema>

export const ExperimentExposureTimeSeriesSchema = z.object({
    variant: z.string(),
    days: z.array(z.string()),
    exposure_counts: z.array(z.number()),
})

export const ExperimentExposureQueryResponseSchema = z.object({
    kind: z.literal('ExperimentExposureQuery'),
    timeseries: z.array(ExperimentExposureTimeSeriesSchema),
    total_exposures: z.record(z.string(), z.number()),
    date_range: z.object({
        date_from: z.string(),
        date_to: z.string().nullable(),
    }),
})

export type ExperimentExposureQueryResponse = z.infer<typeof ExperimentExposureQueryResponseSchema> &
    Pick<
        Schemas.ExperimentExposureQueryResponse,
        'health_findings' | 'health_checks' | 'sample_ratio_mismatch' | 'bias_risk' | 'warnings'
    >

type HealthFinding = Schemas.ExperimentHealthFinding | Schemas.ExperimentExposureHealthFinding
type HealthCheck = Schemas.ExperimentHealthCheckResult | Schemas.ExperimentExposureHealthCheck

/** The health checks of both sources: the configuration checks of `/health/` and the checks of the exposure query. */
export type ExperimentHealthDetails = {
    findings: HealthFinding[]
    checks: HealthCheck[]
    not_run: string[]
}

type ExposureCounts = Pick<
    ExperimentExposureQueryResponse,
    'total_exposures' | 'sample_ratio_mismatch' | 'bias_risk' | 'timeseries' | 'date_range' | 'warnings'
>

export type ExperimentHealthOverview = {
    summary: string
    findings: Pick<HealthFinding, 'severity' | 'code' | 'title'>[]
    details: string
}

export type ExperimentPreLaunchHealth = {
    summary: string
    findings: HealthFinding[]
    details: string
}

export type ExperimentHealthSummary = {
    experiment_id: number
    summary: string
    findings: HealthFinding[]
    checks: HealthCheck[]
    setup?: Schemas.ExperimentHealthSetup
    stale_before?: Schemas.ExperimentHealth['stale_before']
    exposures?: ExposureCounts
}

export type MetricSummary = {
    uuid: string | null
    name: string | null
    metric_type: string | null
    goal: string | null
    source: 'inline' | 'shared'
    saved_metric_id: number | null
    saved_metric_name: string | null
}

export type ResolvedMetricEntry = {
    /** metric is forwarded to the ExperimentQuery body but not read by MCP. */
    metric: unknown
    summary: MetricSummary
}

export type ExperimentMetricResultRow = {
    index: number
    metric: MetricSummary
    data: unknown
}

export interface ExperimentResultsSummary {
    health: ExperimentHealthOverview
    experiment: {
        id: number
        name: string
        description?: string | null | undefined
        feature_flag_key: string
        metrics?: unknown[] | null | undefined
        metrics_secondary?: unknown[] | null | undefined
        saved_metrics?: unknown[] | null | undefined
        start_date?: string | null | undefined
        end_date?: string | null | undefined
        status: 'draft' | 'running' | 'completed'
        variants: Array<{
            key: string
            name?: string | null | undefined
            rollout_percentage?: number | null | undefined
        }>
    }
    exposures: ExposureCounts
    metrics: {
        primary: {
            count: number
            results: ExperimentMetricResultRow[]
        }
        secondary: {
            count: number
            results: ExperimentMetricResultRow[]
        }
    }
}

function toMetricSummary(
    metric: unknown,
    source: 'inline' | 'shared',
    saved: { id: number | null; name: string | null } = { id: null, name: null }
): MetricSummary {
    const m = (metric ?? {}) as Record<string, unknown>
    const queryName = typeof m.name === 'string' ? m.name : null
    // For shared rows, the saved metric's label is what users see in the UI, the
    // inner query.name is internal and often unset or drifted
    const name = source === 'shared' ? (saved.name ?? queryName) : queryName
    return {
        uuid: typeof m.uuid === 'string' ? m.uuid : null,
        name,
        metric_type: typeof m.metric_type === 'string' ? m.metric_type : null,
        goal: typeof m.goal === 'string' ? m.goal : null,
        source,
        saved_metric_id: saved.id,
        saved_metric_name: saved.name,
    }
}

/**
 * The effective definition of a shared metric on one experiment, so that the tool queries the metric
 * the experiment page shows. The API applies the per-experiment overrides from the link metadata to
 * the saved query and serves the result as `effective_query`. The field is null for a legacy shared
 * metric, which takes no overrides.
 *
 * A PostHog server that predates the field, such as an older self-hosted instance, omits it. For that
 * server this function applies the overrides itself. It copies the rules of
 * `apply_saved_metric_overrides` in products/experiments/backend/metric_resolution.py as those
 * servers run them. A server that serves `effective_query` never reaches that code, so a later change
 * to the backend rules does not need a change here.
 */
function sharedMetricDefinition({ query, metadata, effective_query }: SavedMetricAttachment): unknown {
    if (effective_query !== undefined) {
        return effective_query ?? query
    }
    if (query === null || typeof query !== 'object' || Array.isArray(query)) {
        return query
    }
    const saved = query as Record<string, unknown>
    const overrides: Record<string, unknown> = metadata ?? {}
    const breakdowns = Array.isArray(overrides.breakdowns) ? overrides.breakdowns : []
    const hasBreakdowns = breakdowns.length > 0
    const savedBreakdownFilter =
        saved.breakdownFilter !== null && typeof saved.breakdownFilter === 'object' ? saved.breakdownFilter : {}

    const resolved: Record<string, unknown> = {
        ...saved,
        breakdownFilter: {
            ...savedBreakdownFilter,
            breakdowns,
            ...(hasBreakdowns && overrides.breakdown_limit != null
                ? { breakdown_limit: overrides.breakdown_limit }
                : {}),
        },
    }
    if (hasBreakdowns && saved.metric_type === 'funnel' && overrides.breakdownAttributionType != null) {
        resolved.breakdownAttributionType = overrides.breakdownAttributionType
        delete resolved.breakdownAttributionValue
        if (overrides.breakdownAttributionValue != null) {
            resolved.breakdownAttributionValue = overrides.breakdownAttributionValue
        }
    }
    return resolved
}

/**
 * Build the per-position metric entries for a primary/secondary slot, merging the
 * inline metrics on the experiment with the shared metrics (saved_metrics), and
 * ordering them by `*_metrics_ordered_uuids` so the result rows match what users
 * see in the UI. Each entry tracks its source so each result row can be
 * self-describing.
 */
export function buildMetricEntries(experiment: Experiment, slot: 'primary' | 'secondary'): ResolvedMetricEntry[] {
    const inline = (slot === 'primary' ? experiment.metrics : experiment.metrics_secondary) ?? []
    const shared = (experiment.saved_metrics ?? []).filter((sm) => sm.metadata?.type === slot)
    const entries: ResolvedMetricEntry[] = [
        ...inline.map((metric) => ({ metric: metric as unknown, summary: toMetricSummary(metric, 'inline') })),
        ...shared.map((sm) => ({
            metric: sharedMetricDefinition(sm),
            summary: toMetricSummary(sm.query, 'shared', {
                id: typeof sm.saved_metric === 'number' ? sm.saved_metric : null,
                name: typeof sm.name === 'string' ? sm.name : null,
            }),
        })),
    ]

    // Sort by position in *_metrics_ordered_uuids so result rows match the UI.
    // Entries whose uuid isn't listed (legacy or stale ordering) keep their
    // insertion order at the end thanks to stable Array.prototype.sort.
    const orderedUuids =
        (slot === 'primary' ? experiment.primary_metrics_ordered_uuids : experiment.secondary_metrics_ordered_uuids) ??
        []
    if (orderedUuids.length === 0) {
        return entries
    }
    const positionByUuid = new Map<string, number>()
    orderedUuids.forEach((uuid, i) => positionByUuid.set(uuid, i))
    const fallbackPosition = orderedUuids.length
    const position = (entry: ResolvedMetricEntry): number =>
        entry.summary.uuid ? (positionByUuid.get(entry.summary.uuid) ?? fallbackPosition) : fallbackPosition
    return [...entries].sort((a, b) => position(a) - position(b))
}

/**
 * Strip UI-only bulk fields from a query response. The compiled SQL bodies and the
 * per-step session samples can together account for ~90% of the payload. None of it
 * is usable by an MCP caller — `step_sessions` powers the frontend's funnel step-bar
 * "view sessions" linkbacks, and anyone debugging a compiled query should
 * hit the dedicated query API directly. Statistical fields (sum, sum_squares,
 * step_counts, number_of_samples, credible_interval, etc.) are left untouched,
 * including per-breakdown statistics in `breakdown_results` — the sessions inside
 * each breakdown entry are stripped, but the breakdown stats themselves are kept
 * because they are real per-segment analysis data.
 */
function stripBulkFields(data: unknown): unknown {
    if (data === null || typeof data !== 'object') {
        return data
    }
    const {
        clickhouse_sql: _omitSql,
        hogql: _omitHogql,
        baseline: rawBaseline,
        variant_results: rawVariantResults,
        breakdown_results: rawBreakdownResults,
        ...rest
    } = data as Record<string, unknown>

    const stripVariantBulk = (variant: unknown): unknown => {
        if (variant === null || typeof variant !== 'object') {
            return variant
        }
        const { step_sessions: _omitStepSessions, ...variantRest } = variant as Record<string, unknown>
        return variantRest
    }

    const stripBreakdownBulk = (entry: unknown): unknown => {
        if (entry === null || typeof entry !== 'object') {
            return entry
        }
        const { baseline: bdBaseline, variants: bdVariants, ...bdRest } = entry as Record<string, unknown>
        return {
            ...bdRest,
            ...(bdBaseline !== undefined ? { baseline: stripVariantBulk(bdBaseline) } : {}),
            ...(bdVariants !== undefined
                ? {
                      variants: Array.isArray(bdVariants) ? bdVariants.map(stripVariantBulk) : bdVariants,
                  }
                : {}),
        }
    }

    return {
        ...rest,
        ...(rawBaseline !== undefined ? { baseline: stripVariantBulk(rawBaseline) } : {}),
        ...(rawVariantResults !== undefined
            ? {
                  variant_results: Array.isArray(rawVariantResults)
                      ? rawVariantResults.map(stripVariantBulk)
                      : rawVariantResults,
              }
            : {}),
        ...(rawBreakdownResults !== undefined
            ? {
                  breakdown_results: Array.isArray(rawBreakdownResults)
                      ? rawBreakdownResults.map(stripBreakdownBulk)
                      : rawBreakdownResults,
              }
            : {}),
    }
}

const SEVERITIES: HealthFinding['severity'][] = ['critical', 'warning', 'info']
const CHECK_STATUSES: HealthCheck['status'][] = ['passed', 'finding', 'not_applicable', 'not_checked']

// The exposure checks whose warning says that the variants compare users who were not assigned the way the split says.
// They run on the exposure query, apart from `/health/`, so the server's result checks can't step aside for them as
// they do for the checks of `/health/`. The health panel applies the same rule.
const BIAS_EXPOSURE_CHECKS: ReadonlySet<string> = new Set([
    'srm',
    'multiple_variants_share',
    'bias_risk_multiple_excluded',
    'unserved_variant_exposures',
] satisfies Schemas.ExperimentExposureHealthFindingCode[])
const QUESTIONED_RESULT_CHECKS: ReadonlySet<string> = new Set([
    'result_ready',
    'secondary_significance',
] satisfies Schemas.ExperimentHealthCheckKeyEnum[])
// The server's reason when a warning of `/health/` makes a result check step aside.
const RESULTS_QUESTIONED_REASON = 'A warning says that the results can be biased'

export function collectHealth(
    sources: { findings?: HealthFinding[] | null; checks?: HealthCheck[] | null }[],
    notRun: string[] = []
): ExperimentHealthDetails {
    const findings = sources.flatMap((source) => source.findings ?? [])
    // `result_ready` offers to end the experiment, which is the wrong advice on results that can be biased.
    const questioned = findings.some(({ code, severity }) => severity !== 'info' && BIAS_EXPOSURE_CHECKS.has(code))
    return {
        findings: findings
            .filter(({ code }) => !(questioned && QUESTIONED_RESULT_CHECKS.has(code)))
            .sort((a, b) => SEVERITIES.indexOf(a.severity) - SEVERITIES.indexOf(b.severity)),
        checks: sources
            .flatMap((source) => source.checks ?? [])
            .map((check) =>
                questioned && QUESTIONED_RESULT_CHECKS.has(check.key) && check.status === 'finding'
                    ? { ...check, status: 'not_applicable' as const, reason: RESULTS_QUESTIONED_REASON }
                    : check
            ),
        not_run: notRun,
    }
}

function countsText<T extends string>(order: T[], values: T[]): string {
    return order
        .map((value) => [value, values.filter((v) => v === value).length] as const)
        .filter(([, count]) => count > 0)
        .map(([value, count]) => `${count} ${value}`)
        .join(', ')
}

function summaryText({ findings, checks, not_run }: ExperimentHealthDetails): string {
    const findingCounts = countsText(
        SEVERITIES,
        findings.map((finding) => finding.severity)
    )
    const checkCounts = countsText(
        CHECK_STATUSES,
        checks.map((check) => check.status)
    )
    return [`Findings: ${findingCounts || 'none'}.`, `Checks: ${checkCounts || 'none ran'}.`, ...not_run].join(' ')
}

// MCP clients shorten a long tool result by cutting its middle or its end. The overview stays short so that the
// results keep their room, and the agent reads each finding in full from experiment-health-get.
export function overviewHealth(details: ExperimentHealthDetails): ExperimentHealthOverview {
    return {
        summary: summaryText(details),
        findings: details.findings.map(({ severity, code, title }) => ({ severity, code, title })),
        details:
            'Call experiment-health-get with the same id for the evidence and the fix of each finding, and for the status and reason of every check.',
    }
}

// Unlike the overview, this keeps each finding in full. Some checks run only on a draft, so experiment-health-get on the
// launched experiment can't return those findings again.
export function preLaunchHealth(details: ExperimentHealthDetails): ExperimentPreLaunchHealth {
    return {
        summary: summaryText(details),
        findings: details.findings,
        details:
            "These are the configuration checks of the draft, read just before the launch. A finding does not stop the launch. Tell the user each finding and its fix. A fix that says what to do before the launch is now a step to take on the running experiment. If that step changes the feature flag, tell the user to also move the experiment's start date to after the change, because users exposed before it can switch variants.",
    }
}

// The query response also carries its cache and scan metadata, which an agent can't act on.
function exposureCounts({
    total_exposures,
    sample_ratio_mismatch,
    bias_risk,
    timeseries,
    date_range,
    warnings,
}: ExperimentExposureQueryResponse): ExposureCounts {
    return { total_exposures, sample_ratio_mismatch, bias_risk, timeseries, date_range, warnings }
}

export function transformExperimentHealth(
    experimentId: number,
    details: ExperimentHealthDetails,
    setup: Schemas.ExperimentHealthSetup | null,
    exposures: ExperimentExposureQueryResponse | null,
    staleBefore: Schemas.ExperimentHealth['stale_before'] = null
): ExperimentHealthSummary {
    return {
        experiment_id: experimentId,
        summary: summaryText(details),
        findings: details.findings,
        checks: details.checks,
        ...(setup ? { setup } : {}),
        ...(staleBefore ? { stale_before: staleBefore } : {}),
        ...(exposures ? { exposures: exposureCounts(exposures) } : {}),
    }
}

export function transformExperimentResults(input: {
    experiment: Experiment
    exposures: ExperimentExposureQueryResponse
    primaryMetricEntries: ResolvedMetricEntry[]
    secondaryMetricEntries: ResolvedMetricEntry[]
    primaryMetricsResults: unknown[]
    secondaryMetricsResults: unknown[]
    /** Defaults to the exposure checks alone. */
    health?: ExperimentHealthDetails
}): ExperimentResultsSummary {
    const {
        experiment,
        exposures,
        primaryMetricEntries,
        secondaryMetricEntries,
        primaryMetricsResults,
        secondaryMetricsResults,
        health,
    } = input

    const transformedExperiment = {
        id: experiment.id,
        name: experiment.name,
        description: experiment.description,
        feature_flag_key: experiment.feature_flag_key,
        metrics: experiment.metrics,
        metrics_secondary: experiment.metrics_secondary,
        // `effective_query` repeats `query` with the `metadata` overrides applied, so it only spends context.
        saved_metrics:
            experiment.saved_metrics &&
            experiment.saved_metrics.map(({ effective_query: _effective, ...link }) => link),
        start_date: experiment.start_date,
        end_date: experiment.end_date,
        status: (experiment.start_date ? (experiment.end_date ? 'completed' : 'running') : 'draft') as
            | 'draft'
            | 'running'
            | 'completed',
        variants: experiment.feature_flag?.filters?.multivariate?.variants ?? [],
    }

    const buildRows = (
        results: unknown[],
        entries: ResolvedMetricEntry[]
    ): { count: number; results: ExperimentMetricResultRow[] } => {
        if (results.length !== entries.length) {
            // Defensive throwing since the two arrays are paired by index, one result per entry
            throw new Error(
                `experiment-results-get (experiment ${experiment.id}): result/entry length mismatch (${results.length} results, ${entries.length} entries) — this should not happen, please report.`
            )
        }
        // Failed metric queries surface as `data: null` so callers can see "metric N
        // exists and failed" instead of having the row erased and subsequent metric
        // positions shift relative to *_metrics_ordered_uuids.
        return {
            count: results.length,
            results: results.map((result, index) => ({
                index,
                metric: entries[index]!.summary,
                data: stripBulkFields(result),
            })),
        }
    }

    // The health overview comes first so that it survives a client that cuts the end of a long result.
    return {
        health: overviewHealth(
            health ?? collectHealth([{ findings: exposures.health_findings, checks: exposures.health_checks }])
        ),
        experiment: transformedExperiment,
        exposures: exposureCounts(exposures),
        metrics: {
            primary: buildRows(primaryMetricsResults, primaryMetricEntries),
            secondary: buildRows(secondaryMetricsResults, secondaryMetricEntries),
        },
    }
}
