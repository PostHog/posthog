/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 103 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Return a structured personal LLM spend analysis for the requesting user. Pass `date_from` / `date_to` (absolute like `2026-04-23` or relative like `-7d`) to bound the window — defaults to the last 30 days, max 90 days. The `product=<ai_product>` query param is required and scopes the tool / model / day / trace breakdowns to a single product; supported values: posthog_code. `by_product` is always returned for cross-product visibility. `by_day` returns a day-ascending spend series for the scoped product. Pass `bucket_minutes` (5, 15, 30, or 60; the window may span at most 600 buckets) to additionally get `by_bucket`, a time-ascending series with per-bucket cost split into uncached input / output / cache read / cache creation components. Use `refresh=true` to bypass the 5-minute response cache.
 */
export const llmAnalyticsPersonalSpendListQueryDateFromDefault = `-30d`
export const llmAnalyticsPersonalSpendListQueryDateFromMax = 32

export const llmAnalyticsPersonalSpendListQueryDateToMax = 32

export const llmAnalyticsPersonalSpendListQueryLimitDefault = 50
export const llmAnalyticsPersonalSpendListQueryLimitMax = 200

export const llmAnalyticsPersonalSpendListQueryProductMax = 64

export const llmAnalyticsPersonalSpendListQueryRefreshDefault = false

export const LlmAnalyticsPersonalSpendListQueryParams = () => zod.object({
    bucket_minutes: zod
        .union([zod.literal(5), zod.literal(15), zod.literal(30), zod.literal(60)])
        .optional()
        .describe(
            'When set, additionally return a `by_bucket` breakdown: a time-ascending UTC cost series for the scoped product at this bucket size in minutes, with per-bucket cost split into uncached input \/ output \/ cache read \/ cache creation components plus the matching token sums. Supported bucket sizes: 5, 15, 30, 60. The window may span at most 600 buckets of the chosen size (e.g. 50 hours at 5-minute buckets).\n\n\* `5` - 5\n\* `15` - 15\n\* `30` - 30\n\* `60` - 60'
        ),
    date_from: zod
        .string()
        .min(1)
        .max(llmAnalyticsPersonalSpendListQueryDateFromMax)
        .default(llmAnalyticsPersonalSpendListQueryDateFromDefault)
        .describe(
            'Start of the spend window. Accepts absolute dates (`2026-04-23`) or relative strings (`-7d`, `-1m`, etc.) — same parser used elsewhere in PostHog. Defaults to `-30d`. The window between `date_from` and `date_to` cannot exceed 90 days.'
        ),
    date_to: zod
        .string()
        .max(llmAnalyticsPersonalSpendListQueryDateToMax)
        .nullish()
        .describe('End of the spend window. Accepts the same formats as `date_from`. Defaults to `now` when omitted.'),
    limit: zod
        .number()
        .min(1)
        .max(llmAnalyticsPersonalSpendListQueryLimitMax)
        .default(llmAnalyticsPersonalSpendListQueryLimitDefault)
        .describe(
            'Maximum number of rows to return per breakdown (1-200, defaults to 50). Each breakdown returns up to this many rows ordered by cost descending. Per-breakdown `truncated: true` indicates more rows exist beyond the limit.'
        ),
    product: zod
        .string()
        .min(1)
        .max(llmAnalyticsPersonalSpendListQueryProductMax)
        .describe(
            'Required `ai_product` key to scope the tool \/ model \/ trace breakdowns to a single product. Only the following products are currently supported: posthog_code.'
        ),
    refresh: zod
        .boolean()
        .default(llmAnalyticsPersonalSpendListQueryRefreshDefault)
        .describe('If true, bypass the result cache and re-run the underlying queries against ClickHouse.'),
})

export const AiObservabilityOfflineExperimentsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsListQueryApplicationVersionMax = 255

export const aiObservabilityOfflineExperimentsListQueryCursorMax = 2048

export const aiObservabilityOfflineExperimentsListQueryDatasetIdentifierMax = 255

export const aiObservabilityOfflineExperimentsListQueryDatasetRevisionIdentifierMax = 255

export const aiObservabilityOfflineExperimentsListQueryDatasetSourceMax = 255

export const aiObservabilityOfflineExperimentsListQueryLimitDefault = 50
export const aiObservabilityOfflineExperimentsListQueryLimitMax = 100

export const aiObservabilityOfflineExperimentsListQueryModelVersionMax = 255

export const aiObservabilityOfflineExperimentsListQueryPromptVersionMax = 255

export const aiObservabilityOfflineExperimentsListQueryRunSourceMax = 16

export const aiObservabilityOfflineExperimentsListQueryScorerVersionIdsMax = 739

export const aiObservabilityOfflineExperimentsListQuerySearchMax = 400

export const aiObservabilityOfflineExperimentsListQueryStatusesMax = 32

export const aiObservabilityOfflineExperimentsListQuerySuiteKeyMax = 255

export const aiObservabilityOfflineExperimentsListQueryTagMatchDefault = `any`

export const AiObservabilityOfflineExperimentsListQueryParams = () => zod.object({
    application_version: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryApplicationVersionMax)
        .optional()
        .describe('Exact application revision.'),
    created_by: zod.number().min(1).optional().describe("Filter experiments by the author's user ID."),
    created_by_is_null: zod.boolean().optional().describe('Only include experiments without an author.'),
    cursor: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryCursorMax)
        .optional()
        .describe('Continuation cursor returned by the previous page.'),
    dataset_identifier: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryDatasetIdentifierMax)
        .optional()
        .describe('Exact durable dataset identifier.'),
    dataset_revision_identifier: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryDatasetRevisionIdentifierMax)
        .optional()
        .describe('Exact durable dataset revision identifier.'),
    dataset_source: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryDatasetSourceMax)
        .optional()
        .describe('Exact dataset source.'),
    date_from: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe('Inclusive execution start time, in ISO 8601 format.'),
    date_to: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe('Exclusive execution end time, in ISO 8601 format.'),
    limit: zod
        .number()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryLimitMax)
        .default(aiObservabilityOfflineExperimentsListQueryLimitDefault)
        .describe('Page size, from 1 to 100. Defaults to 50.'),
    model_version: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryModelVersionMax)
        .optional()
        .describe('Exact model revision.'),
    prompt_version: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryPromptVersionMax)
        .optional()
        .describe('Exact prompt revision.'),
    run_source: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryRunSourceMax)
        .optional()
        .describe('Filter ci, local, scheduled, or not_specified for omitted run source.'),
    scorer_definition_id: zod.string().optional().describe('Restrict results to this scorer definition.'),
    scorer_version_ids: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryScorerVersionIdsMax)
        .optional()
        .describe('Comma-separated list of at most 20 distinct scorer-version UUIDs.'),
    search: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQuerySearchMax)
        .optional()
        .describe('Search experiment names.'),
    statuses: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQueryStatusesMax)
        .optional()
        .describe(
            'Comma-separated uploading, completed, or failed states. History defaults to completed; lists include all.'
        ),
    suite_key: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsListQuerySuiteKeyMax)
        .optional()
        .describe('Exact evaluation suite identifier.'),
    tag_match: zod
        .enum(['any', 'all'])
        .default(aiObservabilityOfflineExperimentsListQueryTagMatchDefault)
        .describe('Match any selected tag (OR) or all selected tags (AND).\n\n\* `any` - Any\n\* `all` - All'),
    tags: zod
        .string()
        .optional()
        .describe(
            'JSON array of tag names, for example [\"quality\",\"production\"]. Up to 20 tags. An empty array disables tag filtering.'
        ),
})

export const AiObservabilityOfflineExperimentsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsCreateBodyNameMax = 400

export const aiObservabilityOfflineExperimentsCreateBodyExpectedItemCountMin = 0
export const aiObservabilityOfflineExperimentsCreateBodyExpectedItemCountMax = 2147483647

export const aiObservabilityOfflineExperimentsCreateBodyExpectedResultCountMin = 0
export const aiObservabilityOfflineExperimentsCreateBodyExpectedResultCountMax = 2147483647

export const aiObservabilityOfflineExperimentsCreateBodySuiteKeyMax = 255

export const aiObservabilityOfflineExperimentsCreateBodyDatasetSourceMax = 255

export const aiObservabilityOfflineExperimentsCreateBodyDatasetIdentifierMax = 255

export const aiObservabilityOfflineExperimentsCreateBodyDatasetRevisionIdentifierMax = 255

export const aiObservabilityOfflineExperimentsCreateBodyApplicationVersionMax = 255

export const aiObservabilityOfflineExperimentsCreateBodyModelVersionMax = 255

export const aiObservabilityOfflineExperimentsCreateBodyPromptVersionMax = 255

export const AiObservabilityOfflineExperimentsCreateBody = () => zod.object({
    id: zod.string().describe('Caller-generated experiment UUID. Reuse it for exact retries.'),
    name: zod
        .string()
        .max(aiObservabilityOfflineExperimentsCreateBodyNameMax)
        .describe('Display name for this experiment execution.'),
    started_at: zod.iso
        .datetime({ offset: true })
        .describe('Execution start time in ISO 8601 format, supplied by the caller.'),
    run_source: zod
        .union([
            zod
                .enum(['ci', 'local', 'scheduled'])
                .describe('\* `ci` - CI\n\* `local` - Local\n\* `scheduled` - Scheduled'),
            zod.null(),
        ])
        .optional()
        .describe(
            'Where the execution started: ci, local, or scheduled. Omit or use null when unknown.\n\n\* `ci` - CI\n\* `local` - Local\n\* `scheduled` - Scheduled'
        ),
    expected_item_count: zod
        .number()
        .min(aiObservabilityOfflineExperimentsCreateBodyExpectedItemCountMin)
        .max(aiObservabilityOfflineExperimentsCreateBodyExpectedItemCountMax)
        .nullish()
        .describe('Expected number of distinct items. Completion must match this count when supplied.'),
    expected_result_count: zod
        .number()
        .min(aiObservabilityOfflineExperimentsCreateBodyExpectedResultCountMin)
        .max(aiObservabilityOfflineExperimentsCreateBodyExpectedResultCountMax)
        .nullish()
        .describe('Expected number of distinct item\/scorer-version results, including non-success statuses.'),
    suite_key: zod
        .string()
        .max(aiObservabilityOfflineExperimentsCreateBodySuiteKeyMax)
        .nullish()
        .describe('Stable identifier for comparing executions of the same evaluation suite.'),
    experiment_scorer_version_id: zod
        .string()
        .nullish()
        .describe('Exact experiment scorer version. Omit to use the suite default.'),
    dataset_source: zod
        .string()
        .max(aiObservabilityOfflineExperimentsCreateBodyDatasetSourceMax)
        .nullish()
        .describe('Source of an external dataset. Hosted dataset provenance is derived from its revision.'),
    dataset_identifier: zod
        .string()
        .max(aiObservabilityOfflineExperimentsCreateBodyDatasetIdentifierMax)
        .nullish()
        .describe('Stable identifier for the external dataset.'),
    dataset_revision_identifier: zod
        .string()
        .max(aiObservabilityOfflineExperimentsCreateBodyDatasetRevisionIdentifierMax)
        .nullish()
        .describe('Pinned revision identifier of the external dataset.'),
    dataset_revision_id: zod.string().nullish().describe('UUID of a hosted dataset revision in this project.'),
    application_version: zod
        .string()
        .max(aiObservabilityOfflineExperimentsCreateBodyApplicationVersionMax)
        .nullish()
        .describe('Version of the application under evaluation.'),
    model_version: zod
        .string()
        .max(aiObservabilityOfflineExperimentsCreateBodyModelVersionMax)
        .nullish()
        .describe('Version of the model under evaluation.'),
    prompt_version: zod
        .string()
        .max(aiObservabilityOfflineExperimentsCreateBodyPromptVersionMax)
        .nullish()
        .describe('Version of the prompt under evaluation.'),
})

export const AiObservabilityOfflineExperimentsRetrieveParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const AiObservabilityOfflineExperimentsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsPartialUpdateBodyTagsItemMax = 255

export const aiObservabilityOfflineExperimentsPartialUpdateBodyTagsMax = 100

export const AiObservabilityOfflineExperimentsPartialUpdateBody = () => zod.object({
    tags: zod
        .array(zod.string().max(aiObservabilityOfflineExperimentsPartialUpdateBodyTagsItemMax))
        .max(aiObservabilityOfflineExperimentsPartialUpdateBodyTagsMax)
        .optional()
        .describe('Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.'),
})

export const AiObservabilityOfflineExperimentsCompleteCreateParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const AiObservabilityOfflineExperimentsFailCreateParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const AiObservabilityOfflineExperimentsItemsListParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsItemsListQueryCursorMax = 2048

export const aiObservabilityOfflineExperimentsItemsListQueryLimitDefault = 50
export const aiObservabilityOfflineExperimentsItemsListQueryLimitMax = 100

export const aiObservabilityOfflineExperimentsItemsListQueryScorerVersionIdsMax = 739

export const AiObservabilityOfflineExperimentsItemsListQueryParams = () => zod.object({
    cursor: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsItemsListQueryCursorMax)
        .optional()
        .describe('Continuation cursor returned by the previous page.'),
    limit: zod
        .number()
        .min(1)
        .max(aiObservabilityOfflineExperimentsItemsListQueryLimitMax)
        .default(aiObservabilityOfflineExperimentsItemsListQueryLimitDefault)
        .describe('Page size, from 1 to 100. Defaults to 50.'),
    scorer_version_ids: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsItemsListQueryScorerVersionIdsMax)
        .optional()
        .describe('Comma-separated list of at most 20 distinct scorer-version UUIDs.'),
})

export const AiObservabilityOfflineExperimentsItemsRetrieveParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    item_id: zod.string().describe('Item UUID within the experiment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const AiObservabilityOfflineExperimentsItemsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    item_id: zod.string().describe('Item UUID within the experiment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsItemsPartialUpdateBodyRevisionMin = 0

export const aiObservabilityOfflineExperimentsItemsPartialUpdateBodyCaseKeyMax = 255

export const aiObservabilityOfflineExperimentsItemsPartialUpdateBodyTrialMax = 255

export const aiObservabilityOfflineExperimentsItemsPartialUpdateBodyModelVersionMax = 255

export const aiObservabilityOfflineExperimentsItemsPartialUpdateBodyApplicationTraceIdMax = 255

export const AiObservabilityOfflineExperimentsItemsPartialUpdateBody = () => zod.object({
    revision: zod
        .number()
        .min(aiObservabilityOfflineExperimentsItemsPartialUpdateBodyRevisionMin)
        .describe('Revision returned by the latest read of this item, result, or payload.'),
    case_key: zod
        .string()
        .max(aiObservabilityOfflineExperimentsItemsPartialUpdateBodyCaseKeyMax)
        .nullish()
        .describe('Case identifier.'),
    trial: zod
        .string()
        .max(aiObservabilityOfflineExperimentsItemsPartialUpdateBodyTrialMax)
        .nullish()
        .describe('Trial identifier.'),
    model_version: zod
        .string()
        .max(aiObservabilityOfflineExperimentsItemsPartialUpdateBodyModelVersionMax)
        .nullish()
        .describe('Model used for this item.'),
    application_trace_id: zod
        .string()
        .max(aiObservabilityOfflineExperimentsItemsPartialUpdateBodyApplicationTraceIdMax)
        .nullish()
        .describe("Trace for this item's application execution."),
})

export const AiObservabilityOfflineExperimentsItemsPayloadRetrieveParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    item_id: zod.string().describe('Item UUID within the experiment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const AiObservabilityOfflineExperimentsItemsPayloadPartialUpdateParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    item_id: zod.string().describe('Item UUID within the experiment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsItemsPayloadPartialUpdateBodyRevisionMin = 0

export const AiObservabilityOfflineExperimentsItemsPayloadPartialUpdateBody = () => zod.object({
    revision: zod
        .number()
        .min(aiObservabilityOfflineExperimentsItemsPayloadPartialUpdateBodyRevisionMin)
        .describe('Revision returned by the latest read of this item, result, or payload.'),
    payload: zod
        .object({
            input: zod
                .union([
                    zod.record(zod.string(), zod.unknown()),
                    zod.array(zod.unknown()),
                    zod.string(),
                    zod.number(),
                    zod.boolean(),
                    zod.null(),
                ])
                .optional(),
            output: zod
                .union([
                    zod.record(zod.string(), zod.unknown()),
                    zod.array(zod.unknown()),
                    zod.string(),
                    zod.number(),
                    zod.boolean(),
                    zod.null(),
                ])
                .optional(),
            expected_output: zod
                .union([
                    zod.record(zod.string(), zod.unknown()),
                    zod.array(zod.unknown()),
                    zod.string(),
                    zod.number(),
                    zod.boolean(),
                    zod.null(),
                ])
                .optional(),
            metadata: zod.record(zod.string(), zod.unknown()).nullish(),
        })
        .describe('Top-level fields to update. Omitted fields keep their current values.'),
})

export const AiObservabilityOfflineExperimentsItemsResultsListParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    item_id: zod.string().describe('Item UUID within the experiment.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsItemsResultsListQueryCursorMax = 2048

export const aiObservabilityOfflineExperimentsItemsResultsListQueryLimitDefault = 50
export const aiObservabilityOfflineExperimentsItemsResultsListQueryLimitMax = 100

export const aiObservabilityOfflineExperimentsItemsResultsListQueryScorerVersionIdsMax = 739

export const AiObservabilityOfflineExperimentsItemsResultsListQueryParams = () => zod.object({
    cursor: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsItemsResultsListQueryCursorMax)
        .optional()
        .describe('Continuation cursor returned by the previous page.'),
    limit: zod
        .number()
        .min(1)
        .max(aiObservabilityOfflineExperimentsItemsResultsListQueryLimitMax)
        .default(aiObservabilityOfflineExperimentsItemsResultsListQueryLimitDefault)
        .describe('Page size, from 1 to 100. Defaults to 50.'),
    scorer_definition_id: zod.string().optional().describe('Restrict results to this scorer definition.'),
    scorer_version_ids: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsItemsResultsListQueryScorerVersionIdsMax)
        .optional()
        .describe('Comma-separated list of at most 20 distinct scorer-version UUIDs.'),
})

export const AiObservabilityOfflineExperimentsResultCellsRetrieveParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsResultCellsRetrieveQueryItemIdsMax = 1849

export const aiObservabilityOfflineExperimentsResultCellsRetrieveQueryScorerVersionIdsMax = 739

export const AiObservabilityOfflineExperimentsResultCellsRetrieveQueryParams = () => zod.object({
    item_ids: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsResultCellsRetrieveQueryItemIdsMax)
        .describe('Comma-separated list of 1 to 50 distinct item UUIDs belonging to this experiment.'),
    scorer_version_ids: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsResultCellsRetrieveQueryScorerVersionIdsMax)
        .describe('Comma-separated list of 1 to 20 distinct authorized scorer-version UUIDs.'),
})

export const AiObservabilityOfflineExperimentsResultsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    result_id: zod.string().describe('Result UUID within the experiment.'),
})

export const aiObservabilityOfflineExperimentsResultsPartialUpdateBodyRevisionMin = 0

export const aiObservabilityOfflineExperimentsResultsPartialUpdateBodyValueThreeItemMax = 128

export const aiObservabilityOfflineExperimentsResultsPartialUpdateBodyErrorCodeMax = 128

export const AiObservabilityOfflineExperimentsResultsPartialUpdateBody = () => zod.object({
    revision: zod
        .number()
        .min(aiObservabilityOfflineExperimentsResultsPartialUpdateBodyRevisionMin)
        .describe('Revision returned by the latest read of this item, result, or payload.'),
    status: zod
        .enum(['ok', 'error', 'skipped', 'not_applicable'])
        .describe('\* `ok` - OK\n\* `error` - Error\n\* `skipped` - Skipped\n\* `not_applicable` - Not applicable')
        .optional()
        .describe(
            'Execution status for this reported result.\n\n\* `ok` - OK\n\* `error` - Error\n\* `skipped` - Skipped\n\* `not_applicable` - Not applicable'
        ),
    value: zod
        .union([
            zod.number(),
            zod.boolean(),
            zod
                .array(zod.string().max(aiObservabilityOfflineExperimentsResultsPartialUpdateBodyValueThreeItemMax))
                .min(1),
            zod.null(),
        ])
        .optional()
        .describe('Score for a successful result, validated against the pinned version.'),
    error_code: zod
        .string()
        .max(aiObservabilityOfflineExperimentsResultsPartialUpdateBodyErrorCodeMax)
        .nullish()
        .describe('Error code for a failed execution.'),
})

export const AiObservabilityOfflineExperimentsResultsPayloadRetrieveParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    result_id: zod.string().describe('Result UUID within the experiment.'),
})

export const AiObservabilityOfflineExperimentsResultsPayloadPartialUpdateParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    result_id: zod.string().describe('Result UUID within the experiment.'),
})

export const aiObservabilityOfflineExperimentsResultsPayloadPartialUpdateBodyRevisionMin = 0

export const AiObservabilityOfflineExperimentsResultsPayloadPartialUpdateBody = () => zod.object({
    revision: zod
        .number()
        .min(aiObservabilityOfflineExperimentsResultsPayloadPartialUpdateBodyRevisionMin)
        .describe('Revision returned by the latest read of this item, result, or payload.'),
    payload: zod
        .object({
            reasoning: zod.string().nullish(),
            error_message: zod.string().nullish(),
            metadata: zod.record(zod.string(), zod.unknown()).nullish(),
        })
        .describe('Top-level fields to update. Omitted fields keep their current values.'),
})

export const AiObservabilityOfflineExperimentsScorePreviewsCreateParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsScorePreviewsCreateBodyScopeDefault = `item`
export const aiObservabilityOfflineExperimentsScorePreviewsCreateBodyCompositionOneExpressionMax = 1024

export const aiObservabilityOfflineExperimentsScorePreviewsCreateBodyCompositionOneInputsItemAliasMax = 32

export const aiObservabilityOfflineExperimentsScorePreviewsCreateBodyCompositionOneInputsItemAliasRegExp = new RegExp(
    '^[a-z][a-z0-9_]{0,31}$'
)
export const aiObservabilityOfflineExperimentsScorePreviewsCreateBodyCompositionOneInputsItemCategoryMax = 128

export const aiObservabilityOfflineExperimentsScorePreviewsCreateBodyConfigOneOneOptionsItemKeyMax = 128

export const aiObservabilityOfflineExperimentsScorePreviewsCreateBodyConfigOneOneOptionsItemLabelMax = 256

export const aiObservabilityOfflineExperimentsScorePreviewsCreateBodyConfigOneOnePassingRuleOneCategoriesItemMax = 128

export const AiObservabilityOfflineExperimentsScorePreviewsCreateBody = () => zod.object({
    scope: zod
        .enum(['item', 'experiment'])
        .describe('\* `item` - Item\n\* `experiment` - Experiment')
        .default(aiObservabilityOfflineExperimentsScorePreviewsCreateBodyScopeDefault),
    kind: zod
        .enum(['categorical', 'numeric', 'boolean'])
        .describe('\* `categorical` - categorical\n\* `numeric` - numeric\n\* `boolean` - boolean')
        .describe(
            'Expected formula output kind.\n\n\* `categorical` - categorical\n\* `numeric` - numeric\n\* `boolean` - boolean'
        ),
    composition: zod
        .object({
            expression: zod
                .string()
                .max(aiObservabilityOfflineExperimentsScorePreviewsCreateBodyCompositionOneExpressionMax)
                .describe(
                    'Formula using the declared input aliases. Supports +, -, \*, \/, comparisons, and\/or\/not, conditional expressions, and number(), min(), max(), abs(). Boolean inputs are raw values: number(True) is 1 and number(False) is 0, regardless of passing rules. Categorical inputs are lists of keys: use \"good\" in relevance. Examples: (2 \* precision + recall) \/ 3; safe and correct; \"good\" if correct else \"bad\". Every input alias must appear. Line breaks are allowed. Arithmetic results use 12 significant digits. Up to 1,024 characters and 16 input scorers.'
                ),
            inputs: zod
                .array(
                    zod.object({
                        alias: zod
                            .string()
                            .max(
                                aiObservabilityOfflineExperimentsScorePreviewsCreateBodyCompositionOneInputsItemAliasMax
                            )
                            .regex(
                                aiObservabilityOfflineExperimentsScorePreviewsCreateBodyCompositionOneInputsItemAliasRegExp
                            )
                            .describe(
                                'Input name used in the formula. Start with a lowercase letter; use letters, digits, and underscores.'
                            ),
                        scorer_version_id: zod
                            .string()
                            .describe(
                                "Version of the input item scorer. Experiment formulas use its definition to find the run's results unless the version policy is exact."
                            ),
                        statistic: zod
                            .enum(['pass_rate', 'mean', 'true_rate', 'category_rate'])
                            .optional()
                            .describe(
                                '\* `pass_rate` - pass_rate\n\* `mean` - mean\n\* `true_rate` - true_rate\n\* `category_rate` - category_rate'
                            ),
                        version_policy: zod
                            .enum(['run', 'exact', 'combine'])
                            .optional()
                            .describe('\* `run` - run\n\* `exact` - exact\n\* `combine` - combine'),
                        category: zod
                            .string()
                            .max(
                                aiObservabilityOfflineExperimentsScorePreviewsCreateBodyCompositionOneInputsItemCategoryMax
                            )
                            .optional(),
                    })
                )
                .describe(
                    'Named inputs. Item formulas use reported results from exact versions. Experiment formulas use statistics from item scorers.'
                ),
        })
        .describe('Formula and pinned input versions to validate without saving.'),
    config: zod
        .union([
            zod.object({
                options: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .max(
                                    aiObservabilityOfflineExperimentsScorePreviewsCreateBodyConfigOneOneOptionsItemKeyMax
                                )
                                .describe(
                                    'Stable option key. Use lowercase letters, numbers, underscores, or hyphens.'
                                ),
                            label: zod
                                .string()
                                .max(
                                    aiObservabilityOfflineExperimentsScorePreviewsCreateBodyConfigOneOneOptionsItemLabelMax
                                )
                                .describe('Human-readable option label.'),
                        })
                    )
                    .describe('Ordered categorical options available to the scorer.'),
                selection_mode: zod
                    .enum(['single', 'multiple'])
                    .describe('\* `single` - single\n\* `multiple` - multiple')
                    .optional()
                    .describe(
                        'Whether reviewers can select one option or multiple options. Defaults to `single`.\n\n\* `single` - single\n\* `multiple` - multiple'
                    ),
                min_selections: zod
                    .number()
                    .min(1)
                    .nullish()
                    .describe(
                        'Optional minimum number of options that can be selected when `selection_mode` is `multiple`.'
                    ),
                max_selections: zod
                    .number()
                    .min(1)
                    .nullish()
                    .describe(
                        'Optional maximum number of options that can be selected when `selection_mode` is `multiple`.'
                    ),
                passing_rule: zod
                    .union([
                        zod.object({
                            categories: zod
                                .array(
                                    zod
                                        .string()
                                        .max(
                                            aiObservabilityOfflineExperimentsScorePreviewsCreateBodyConfigOneOnePassingRuleOneCategoriesItemMax
                                        )
                                )
                                .describe(
                                    'Passing category keys. Every returned category must be included. An empty list makes all accepted offline results fail.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional passing categories. Omit or set null for neutral scores. Each scorer version keeps its own rule.'
                    ),
            }),
            zod.object({
                min: zod.number().nullish().describe('Optional inclusive minimum score.'),
                max: zod.number().nullish().describe('Optional inclusive maximum score.'),
                step: zod
                    .number()
                    .nullish()
                    .describe('Optional increment step for numeric input, for example 1 or 0.5.'),
                passing_rule: zod
                    .union([
                        zod.object({
                            operator: zod
                                .enum(['gte', 'lte'])
                                .describe('\* `gte` - At or above\n\* `lte` - At or below')
                                .describe(
                                    'Pass at or above (gte), or at or below (lte), the threshold.\n\n\* `gte` - At or above\n\* `lte` - At or below'
                                ),
                            threshold: zod
                                .number()
                                .describe('Finite passing threshold within any configured score bounds.'),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional passing rule. Omit or set null for neutral scores. Each scorer version keeps its own rule.'
                    ),
            }),
            zod.object({
                true_is_failure: zod
                    .boolean()
                    .nullish()
                    .describe(
                        'Whether true means failure. False, omitted, or null means true passes in offline evaluations.'
                    ),
                true_label: zod.string().optional().describe('Optional label for a true value.'),
                false_label: zod.string().optional().describe('Optional label for a false value.'),
            }),
        ])
        .optional()
        .describe('Output configuration to check literal categories and composite scoring rules.'),
})

export const AiObservabilityOfflineExperimentsScorerSummariesListParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsScorerSummariesListQueryCursorMax = 2048

export const aiObservabilityOfflineExperimentsScorerSummariesListQueryLimitDefault = 50
export const aiObservabilityOfflineExperimentsScorerSummariesListQueryLimitMax = 100

export const aiObservabilityOfflineExperimentsScorerSummariesListQueryScorerVersionIdsMax = 739

export const AiObservabilityOfflineExperimentsScorerSummariesListQueryParams = () => zod.object({
    cursor: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsScorerSummariesListQueryCursorMax)
        .optional()
        .describe('Continuation cursor returned by the previous page.'),
    limit: zod
        .number()
        .min(1)
        .max(aiObservabilityOfflineExperimentsScorerSummariesListQueryLimitMax)
        .default(aiObservabilityOfflineExperimentsScorerSummariesListQueryLimitDefault)
        .describe('Page size, from 1 to 100. Defaults to 50.'),
    scorer_definition_id: zod.string().optional().describe('Restrict results to this scorer definition.'),
    scorer_version_ids: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineExperimentsScorerSummariesListQueryScorerVersionIdsMax)
        .optional()
        .describe('Comma-separated list of at most 20 distinct scorer-version UUIDs.'),
})

export const AiObservabilityOfflineExperimentsUploadCreateParams = () => zod.object({
    id: zod.string().describe('Experiment UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemModelVersionMax = 255

export const aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemCaseKeyMax = 255

export const aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemTrialMax = 255

export const aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemDatasetItemIdentifierMax = 255

export const aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemDatasetItemVersionIdentifierMax = 255

export const aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemApplicationTraceIdMax = 255

export const aiObservabilityOfflineExperimentsUploadCreateBodyItemsMax = 1000

export const aiObservabilityOfflineExperimentsUploadCreateBodyResultsItemStatusDefault = `ok`
export const aiObservabilityOfflineExperimentsUploadCreateBodyResultsItemValueThreeItemMax = 128

export const aiObservabilityOfflineExperimentsUploadCreateBodyResultsItemErrorCodeMax = 128

export const aiObservabilityOfflineExperimentsUploadCreateBodyResultsItemEvaluatorTraceIdMax = 255

export const aiObservabilityOfflineExperimentsUploadCreateBodyResultsMax = 1000

export const AiObservabilityOfflineExperimentsUploadCreateBody = () => zod.object({
    items: zod
        .array(
            zod.object({
                id: zod
                    .string()
                    .describe('Caller-generated UUID for one input\/output execution. Reuse for exact retries.'),
                model_version: zod
                    .string()
                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemModelVersionMax)
                    .nullish()
                    .describe("Model used for this item. Omitted or null values inherit the experiment's model."),
                case_key: zod
                    .string()
                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemCaseKeyMax)
                    .nullish()
                    .describe('Stable case identifier for matching inputs across experiments.'),
                trial: zod
                    .string()
                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemTrialMax)
                    .nullish()
                    .describe('Identifier for a repeated execution of the same case.'),
                dataset_item_identifier: zod
                    .string()
                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemDatasetItemIdentifierMax)
                    .nullish()
                    .describe('Stable item identifier in an external dataset.'),
                dataset_item_version_identifier: zod
                    .string()
                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemDatasetItemVersionIdentifierMax)
                    .nullish()
                    .describe('Pinned item-version identifier in an external dataset.'),
                dataset_item_version_id: zod
                    .string()
                    .nullish()
                    .describe("UUID of the hosted item version in the experiment's dataset revision."),
                application_trace_id: zod
                    .string()
                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyItemsItemApplicationTraceIdMax)
                    .nullish()
                    .describe('Trace identifier for the application execution that produced this output.'),
                payload: zod
                    .object({
                        input: zod
                            .union([
                                zod.record(zod.string(), zod.unknown()),
                                zod.array(zod.unknown()),
                                zod.string(),
                                zod.number(),
                                zod.boolean(),
                                zod.null(),
                            ])
                            .optional(),
                        output: zod
                            .union([
                                zod.record(zod.string(), zod.unknown()),
                                zod.array(zod.unknown()),
                                zod.string(),
                                zod.number(),
                                zod.boolean(),
                                zod.null(),
                            ])
                            .optional(),
                        expected_output: zod
                            .union([
                                zod.record(zod.string(), zod.unknown()),
                                zod.array(zod.unknown()),
                                zod.string(),
                                zod.number(),
                                zod.boolean(),
                                zod.null(),
                            ])
                            .optional(),
                        metadata: zod.record(zod.string(), zod.unknown()).nullish(),
                    })
                    .optional()
                    .describe(
                        'Optional input\/output payload, up to 1 MiB and 32 JSON levels. Omission, {} and null properties differ.'
                    ),
            })
        )
        .max(aiObservabilityOfflineExperimentsUploadCreateBodyItemsMax)
        .optional()
        .describe(
            'Complete immutable declarations for referenced items. Omit existing items to reuse them without a payload.'
        ),
    results: zod
        .array(
            zod.object({
                item_id: zod
                    .string()
                    .describe('UUID of an item declared in this request or already accepted in this experiment.'),
                scorer_version_id: zod.string().describe('Exact UUID of an existing scorer version in this project.'),
                calculate: zod
                    .boolean()
                    .optional()
                    .describe(
                        "Set true only for composite scorers to calculate this item's result from the saved formula. Supply only item_id, scorer_version_id, and calculate. Include every pinned input result, or reuse stored inputs with evaluation:read and llm_analytics:read. For reported scorers, omit this flag or set false and supply the result."
                    ),
                status: zod
                    .enum(['ok', 'error', 'skipped', 'not_applicable'])
                    .describe(
                        '\* `ok` - OK\n\* `error` - Error\n\* `skipped` - Skipped\n\* `not_applicable` - Not applicable'
                    )
                    .default(aiObservabilityOfflineExperimentsUploadCreateBodyResultsItemStatusDefault)
                    .describe(
                        'Outcome of this scorer execution.\n\n\* `ok` - OK\n\* `error` - Error\n\* `skipped` - Skipped\n\* `not_applicable` - Not applicable'
                    ),
                value: zod
                    .union([
                        zod.number(),
                        zod.boolean(),
                        zod
                            .array(
                                zod
                                    .string()
                                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyResultsItemValueThreeItemMax)
                            )
                            .min(1),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Required for an ok reported result: finite number, boolean, or distinct category keys matching the scorer version. Omit when calculate is true.'
                    ),
                error_code: zod
                    .string()
                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyResultsItemErrorCodeMax)
                    .nullish()
                    .describe('Optional stable error code, permitted only for error outcomes.'),
                evaluator_trace_id: zod
                    .string()
                    .max(aiObservabilityOfflineExperimentsUploadCreateBodyResultsItemEvaluatorTraceIdMax)
                    .nullish()
                    .describe('Trace identifier of the evaluator that produced this result.'),
                evaluated_at: zod.iso
                    .datetime({ offset: true })
                    .nullish()
                    .describe('Caller-supplied evaluation time in ISO 8601 format.'),
                payload: zod
                    .object({
                        reasoning: zod.string().nullish(),
                        error_message: zod.string().nullish(),
                        metadata: zod.record(zod.string(), zod.unknown()).nullish(),
                    })
                    .optional()
                    .describe('Optional reasoning, error message, and metadata, up to 256 KiB and 32 JSON levels.'),
            })
        )
        .min(1)
        .max(aiObservabilityOfflineExperimentsUploadCreateBodyResultsMax)
        .describe('One to 1,000 unique item\/scorer-version results. The entire request commits atomically.'),
})

export const AiObservabilityOfflineScorersHistoryListParams = () => zod.object({
    id: zod.string().describe('Scorer definition UUID.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const aiObservabilityOfflineScorersHistoryListQueryApplicationVersionMax = 255

export const aiObservabilityOfflineScorersHistoryListQueryCursorMax = 2048

export const aiObservabilityOfflineScorersHistoryListQueryDatasetIdentifierMax = 255

export const aiObservabilityOfflineScorersHistoryListQueryDatasetRevisionIdentifierMax = 255

export const aiObservabilityOfflineScorersHistoryListQueryDatasetSourceMax = 255

export const aiObservabilityOfflineScorersHistoryListQueryLimitDefault = 50
export const aiObservabilityOfflineScorersHistoryListQueryLimitMax = 100

export const aiObservabilityOfflineScorersHistoryListQueryModelVersionMax = 255

export const aiObservabilityOfflineScorersHistoryListQueryPromptVersionMax = 255

export const aiObservabilityOfflineScorersHistoryListQueryRunSourceMax = 16

export const aiObservabilityOfflineScorersHistoryListQueryScorerVersionIdsMax = 739

export const aiObservabilityOfflineScorersHistoryListQuerySearchMax = 400

export const aiObservabilityOfflineScorersHistoryListQueryStatusesMax = 32

export const aiObservabilityOfflineScorersHistoryListQuerySuiteKeyMax = 255

export const aiObservabilityOfflineScorersHistoryListQueryTagMatchDefault = `any`

export const AiObservabilityOfflineScorersHistoryListQueryParams = () => zod.object({
    application_version: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryApplicationVersionMax)
        .optional()
        .describe('Exact application revision.'),
    breakdown: zod
        .enum(['model_version', 'prompt_version', 'application_version', 'suite_key', 'run_source'])
        .optional()
        .describe(
            "Split history by this property. Model uses the run's model for experiment scores. For item scores it uses the item's model, falling back to the run's model.\n\n\* `model_version` - Model\n\* `prompt_version` - Prompt version\n\* `application_version` - Application version\n\* `suite_key` - Suite\n\* `run_source` - Run source"
        ),
    created_by: zod.number().min(1).optional().describe("Filter experiments by the author's user ID."),
    created_by_is_null: zod.boolean().optional().describe('Only include experiments without an author.'),
    cursor: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryCursorMax)
        .optional()
        .describe('Continuation cursor returned by the previous page.'),
    dataset_identifier: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryDatasetIdentifierMax)
        .optional()
        .describe('Exact durable dataset identifier.'),
    dataset_revision_identifier: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryDatasetRevisionIdentifierMax)
        .optional()
        .describe('Exact durable dataset revision identifier.'),
    dataset_source: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryDatasetSourceMax)
        .optional()
        .describe('Exact dataset source.'),
    date_from: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe('Inclusive execution start time, in ISO 8601 format.'),
    date_to: zod.iso
        .datetime({ offset: true })
        .optional()
        .describe('Exclusive execution end time, in ISO 8601 format.'),
    limit: zod
        .number()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryLimitMax)
        .default(aiObservabilityOfflineScorersHistoryListQueryLimitDefault)
        .describe('Page size, from 1 to 100. Defaults to 50.'),
    model_version: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryModelVersionMax)
        .optional()
        .describe('Exact model revision.'),
    prompt_version: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryPromptVersionMax)
        .optional()
        .describe('Exact prompt revision.'),
    run_source: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryRunSourceMax)
        .optional()
        .describe('Filter ci, local, scheduled, or not_specified for omitted run source.'),
    scorer_version_ids: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryScorerVersionIdsMax)
        .optional()
        .describe('Comma-separated list of at most 20 distinct scorer-version UUIDs.'),
    search: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQuerySearchMax)
        .optional()
        .describe('Search experiment names.'),
    statuses: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQueryStatusesMax)
        .optional()
        .describe(
            'Comma-separated uploading, completed, or failed states. History defaults to completed; lists include all.'
        ),
    suite_key: zod
        .string()
        .min(1)
        .max(aiObservabilityOfflineScorersHistoryListQuerySuiteKeyMax)
        .optional()
        .describe('Exact evaluation suite identifier.'),
    tag_match: zod
        .enum(['any', 'all'])
        .default(aiObservabilityOfflineScorersHistoryListQueryTagMatchDefault)
        .describe('Match any selected tag (OR) or all selected tags (AND).\n\n\* `any` - Any\n\* `all` - All'),
    tags: zod
        .string()
        .optional()
        .describe(
            'JSON array of tag names, for example [\"quality\",\"production\"]. Up to 20 tags. An empty array disables tag filtering.'
        ),
})

/**
 * List a dataset's current items or its exact contents at a prior revision.
 */
export const DatasetItemsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const datasetItemsListQueryArchivedDefault = false
export const datasetItemsListQueryLimitMax = 25

export const DatasetItemsListQueryParams = () => zod.object({
    archived: zod
        .boolean()
        .default(datasetItemsListQueryArchivedDefault)
        .describe('Return archived items instead of active items.'),
    dataset: zod.string().describe('Dataset whose items should be returned.'),
    limit: zod.number().max(datasetItemsListQueryLimitMax).optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    revision: zod.number().min(1).optional().describe('Return the exact dataset snapshot at this revision.'),
})

/**
 * Create an item and its first immutable version. An identical client item ID retry returns the existing item. A different payload or an archived match returns a conflict.
 */
export const DatasetItemsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const datasetItemsCreateBodyClientItemIdMax = 255

export const datasetItemsCreateBodySourceTraceIdMax = 255

export const datasetItemsCreateBodySourceEventIdMax = 255

export const DatasetItemsCreateBody = () => zod.object({
    dataset: zod.string().describe('Dataset that will own the item.'),
    client_item_id: zod
        .string()
        .max(datasetItemsCreateBodyClientItemIdMax)
        .nullish()
        .describe('Optional case-sensitive stable key used for idempotent creates. It cannot be changed.'),
    input: zod
        .union([
            zod.record(zod.string(), zod.unknown()),
            zod.array(zod.unknown()),
            zod.string(),
            zod.number(),
            zod.boolean(),
        ])
        .describe('Input supplied to the system under test. Any non-null JSON value is accepted.'),
    expected_output: zod
        .union([
            zod.union([
                zod.record(zod.string(), zod.unknown()),
                zod.array(zod.unknown()),
                zod.string(),
                zod.number(),
                zod.boolean(),
            ]),
            zod.null(),
        ])
        .optional()
        .describe('Optional user-authored expected output.'),
    source_output: zod
        .union([
            zod.union([
                zod.record(zod.string(), zod.unknown()),
                zod.array(zod.unknown()),
                zod.string(),
                zod.number(),
                zod.boolean(),
            ]),
            zod.null(),
        ])
        .optional()
        .describe('Optional actual output captured from the source trace.'),
    metadata: zod.record(zod.string(), zod.unknown()).optional().describe('Optional JSON object with item metadata.'),
    source_trace_id: zod
        .string()
        .max(datasetItemsCreateBodySourceTraceIdMax)
        .nullish()
        .describe('Trace ID copied from the source event.'),
    source_event_id: zod
        .string()
        .max(datasetItemsCreateBodySourceEventIdMax)
        .nullish()
        .describe('Event ID copied from the source trace.'),
    source_timestamp: zod.iso
        .datetime({ offset: true })
        .nullish()
        .describe('Timestamp needed to retrieve the event-backed source trace.'),
})

/**
 * Retrieve the current item version or the version visible at an exact dataset revision.
 */
export const DatasetItemsRetrieveParams = () => zod.object({
    dataset_item_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const DatasetItemsRetrieveQueryParams = () => zod.object({
    revision: zod.number().min(1).optional().describe('Return the item as it appeared at this exact dataset revision.'),
})

/**
 * Create a new immutable item version from editable fields.
 */
export const DatasetItemsPartialUpdateParams = () => zod.object({
    dataset_item_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const DatasetItemsPartialUpdateBody = () => zod.object({
    base_version: zod.number().min(1).describe('Current item version observed by the caller.'),
    input: zod
        .union([
            zod.record(zod.string(), zod.unknown()),
            zod.array(zod.unknown()),
            zod.string(),
            zod.number(),
            zod.boolean(),
        ])
        .optional()
        .describe('Replacement input. Omit to keep the current value.'),
    expected_output: zod
        .union([
            zod.record(zod.string(), zod.unknown()),
            zod.array(zod.unknown()),
            zod.string(),
            zod.number(),
            zod.boolean(),
            zod.null(),
        ])
        .optional()
        .describe('Replacement expected output. Send null to clear it.'),
    metadata: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe('Replacement metadata object. Send an empty object to clear it.'),
})

/**
 * Archive an active item by creating a new immutable version.
 */
export const DatasetItemsArchiveParams = () => zod.object({
    dataset_item_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const DatasetItemsArchiveBody = () => zod.object({
    base_version: zod.number().min(1).describe('Current item version observed by the caller.'),
})

/**
 * Restore an archived item by copying content into a new immutable version.
 */
export const DatasetItemsRestoreParams = () => zod.object({
    dataset_item_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const DatasetItemsRestoreBody = () => zod.object({
    base_version: zod.number().min(1).describe('Current item version observed by the caller.'),
    source_version: zod
        .number()
        .min(1)
        .nullish()
        .describe("Historical version to copy. Omit to restore the archived version's content."),
})

/**
 * List every immutable version of an item, newest first.
 */
export const DatasetItemsVersionsListParams = () => zod.object({
    dataset_item_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const datasetItemsVersionsListQueryLimitMax = 100

export const DatasetItemsVersionsListQueryParams = () => zod.object({
    limit: zod
        .number()
        .max(datasetItemsVersionsListQueryLimitMax)
        .optional()
        .describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

/**
 * List active datasets by default, or archived datasets when requested.
 */
export const DatasetsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const datasetsListQueryArchivedDefault = false
export const datasetsListQueryIdInMax = 100

export const datasetsListQueryLimitMax = 100

export const datasetsListQueryOrderByDefault = `-created_at`

export const datasetsListQueryTagMatchDefault = `any`

export const DatasetsListQueryParams = () => zod.object({
    archived: zod
        .boolean()
        .default(datasetsListQueryArchivedDefault)
        .describe('Return archived datasets instead of active datasets.'),
    id__in: zod
        .array(zod.string())
        .min(1)
        .max(datasetsListQueryIdInMax)
        .optional()
        .describe('Filter to these dataset IDs. Repeat the parameter or pass one comma-separated list, up to 100 IDs.'),
    limit: zod.number().max(datasetsListQueryLimitMax).optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    order_by: zod
        .string()
        .min(1)
        .default(datasetsListQueryOrderByDefault)
        .describe(
            'Field and direction used to order results.\n\n\* `created_at` - created_at\n\* `-created_at` - -created_at\n\* `updated_at` - updated_at\n\* `-updated_at` - -updated_at'
        ),
    search: zod.string().min(1).optional().describe('Search dataset names, descriptions, and metadata.'),
    tag_match: zod
        .enum(['any', 'all'])
        .default(datasetsListQueryTagMatchDefault)
        .describe(
            'Match any selected tag (OR) or all selected tags (AND). Additional tags are allowed.\n\n\* `any` - Any\n\* `all` - All'
        ),
    tags: zod
        .string()
        .optional()
        .describe(
            'JSON array of tag names, for example [\"quality\",\"production\"]. Up to 20 tags. An empty array disables tag filtering.'
        ),
})

/**
 * Create an empty dataset. Its first revision is created with its first item.
 */
export const DatasetsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const datasetsCreateBodyTagsItemMax = 255

export const datasetsCreateBodyTagsMax = 100

export const datasetsCreateBodyNameMax = 400

export const datasetsCreateBodyDescriptionDefault = ``
export const datasetsCreateBodyDescriptionMax = 10000

export const DatasetsCreateBody = () => zod.object({
    tags: zod
        .array(zod.string().max(datasetsCreateBodyTagsItemMax))
        .max(datasetsCreateBodyTagsMax)
        .optional()
        .describe('Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.'),
    name: zod.string().max(datasetsCreateBodyNameMax).describe('Dataset name. Names are unique within a project.'),
    description: zod
        .string()
        .max(datasetsCreateBodyDescriptionMax)
        .default(datasetsCreateBodyDescriptionDefault)
        .describe('Optional description of what the dataset contains.'),
    metadata: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe('Optional JSON object with descriptive dataset metadata.'),
})

/**
 * Retrieve an active or archived dataset.
 */
export const DatasetsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this dataset.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Update descriptive dataset fields without changing its revision.
 */
export const DatasetsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this dataset.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const datasetsPartialUpdateBodyTagsItemMax = 255

export const datasetsPartialUpdateBodyTagsMax = 100

export const datasetsPartialUpdateBodyNameMax = 400

export const datasetsPartialUpdateBodyDescriptionMax = 10000

export const DatasetsPartialUpdateBody = () => zod.object({
    tags: zod
        .array(zod.string().max(datasetsPartialUpdateBodyTagsItemMax))
        .max(datasetsPartialUpdateBodyTagsMax)
        .optional()
        .describe('Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.'),
    name: zod
        .string()
        .max(datasetsPartialUpdateBodyNameMax)
        .optional()
        .describe('New dataset name. Names are unique within a project.'),
    description: zod
        .string()
        .max(datasetsPartialUpdateBodyDescriptionMax)
        .optional()
        .describe('New dataset description.'),
    metadata: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe('Replacement JSON object for descriptive dataset metadata.'),
})

/**
 * Archive a dataset. Archived datasets remain readable and reject item mutations.
 */
export const DatasetsArchiveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this dataset.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Restore an archived dataset without changing its item states.
 */
export const DatasetsRestoreParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this dataset.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * List immutable dataset revisions, newest first.
 */
export const DatasetsRevisionsListParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this dataset.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const datasetsRevisionsListQueryLimitMax = 100

export const DatasetsRevisionsListQueryParams = () => zod.object({
    limit: zod
        .number()
        .max(datasetsRevisionsListQueryLimitMax)
        .optional()
        .describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

export const EvaluationDirectoriesListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const EvaluationDirectoriesCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationDirectoriesCreateBodyNameMax = 400

export const EvaluationDirectoriesCreateBody = () => zod.object({
    name: zod
        .string()
        .max(evaluationDirectoriesCreateBodyNameMax)
        .describe('Directory name shown in the online evals list.'),
})

export const EvaluationDirectoriesRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation directory.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const EvaluationDirectoriesPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation directory.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationDirectoriesPartialUpdateBodyNameMax = 400

export const EvaluationDirectoriesPartialUpdateBody = () => zod.object({
    name: zod
        .string()
        .max(evaluationDirectoriesPartialUpdateBodyNameMax)
        .optional()
        .describe('Directory name shown in the online evals list.'),
})

export const EvaluationDirectoriesDestroyParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation directory.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Create a new evaluation run.
 *
 * This endpoint validates the request and enqueues a Temporal workflow
 * to asynchronously execute the evaluation.
 */
export const EvaluationRunsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationRunsCreateBodyEventDefault = `$ai_generation`

export const EvaluationRunsCreateBody = () => zod.object({
    evaluation_id: zod.string().describe('UUID of the evaluation to run.'),
    target_event_id: zod.string().describe('UUID of the $ai_generation event to evaluate.'),
    timestamp: zod.iso
        .datetime({ offset: true })
        .describe('ISO 8601 timestamp of the target event (needed for efficient ClickHouse lookup).'),
    event: zod
        .string()
        .default(evaluationRunsCreateBodyEventDefault)
        .describe("Event name. Defaults to '$ai_generation'."),
    distinct_id: zod.string().nullish().describe('Distinct ID of the event (optional, improves lookup performance).'),
})

export const EvaluationsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const EvaluationsListQueryParams = () => zod.object({
    directory_id: zod.string().optional().describe('Filter evaluations by directory UUID.'),
    directory_id__isnull: zod.boolean().optional().describe('Filter evaluations by whether they are at the top level.'),
    enabled: zod.boolean().optional().describe('Filter by enabled status'),
    evaluation_type: zod
        .enum(['hog', 'llm_judge', 'sentiment'])
        .optional()
        .describe(
            'Filter by evaluation type\n\n\* `llm_judge` - LLM as a judge\n\* `hog` - Hog\n\* `sentiment` - Sentiment analysis'
        ),
    id__in: zod.array(zod.string()).optional().describe('Multiple values may be separated by commas.'),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    order_by: zod
        .array(zod.string())
        .optional()
        .describe(
            'Ordering\n\n\* `created_at` - Created At\n\* `-created_at` - Created At (descending)\n\* `updated_at` - Updated At\n\* `-updated_at` - Updated At (descending)\n\* `name` - Name\n\* `-name` - Name (descending)'
        ),
    search: zod.string().optional().describe('Search in name or description'),
})

export const EvaluationsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationsCreateBodyNameMax = 400

export const evaluationsCreateBodyEvaluationConfigThreeSourceDefault = `user_messages`
export const evaluationsCreateBodyOutputConfigDecisionThresholdMin = 0
export const evaluationsCreateBodyOutputConfigDecisionThresholdMax = 1

export const evaluationsCreateBodyOutputConfigStepExclusiveMin = 0

export const evaluationsCreateBodyOutputConfigOptionsItemKeyMax = 128

export const evaluationsCreateBodyOutputConfigOptionsItemKeyRegExp = new RegExp('^[a-z0-9]+(?:[_-][a-z0-9]+)\*$')
export const evaluationsCreateBodyOutputConfigOptionsItemLabelMax = 256

export const evaluationsCreateBodyOutputConfigOptionsMax = 100

export const evaluationsCreateBodyConditionsItemIdMax = 100

export const evaluationsCreateBodyConditionsItemRolloutPercentageDefault = 100
export const evaluationsCreateBodyConditionsItemRolloutPercentageMin = 0
export const evaluationsCreateBodyConditionsItemRolloutPercentageMax = 100

export const evaluationsCreateBodyTargetConfigWindowSecondsMin = 10
export const evaluationsCreateBodyTargetConfigWindowSecondsMax = 604800

export const evaluationsCreateBodyTargetConfigQuietPeriodSecondsMin = 10
export const evaluationsCreateBodyTargetConfigQuietPeriodSecondsMax = 86400

export const evaluationsCreateBodyTargetConfigMaxAgeSecondsMin = 60
export const evaluationsCreateBodyTargetConfigMaxAgeSecondsMax = 604800

export const evaluationsCreateBodyModelConfigurationOneModelMax = 100

export const EvaluationsCreateBody = () => zod
    .object({
        name: zod.string().max(evaluationsCreateBodyNameMax).describe('Name of the evaluation.'),
        description: zod.string().optional().describe('Optional description of what this evaluation checks.'),
        directory_id: zod
            .string()
            .nullish()
            .describe('Directory containing the evaluation. Pass null to move the evaluation to the top level.'),
        enabled: zod
            .boolean()
            .optional()
            .describe('Whether the evaluation runs automatically on new $ai_generation events.'),
        evaluation_type: zod
            .enum(['llm_judge', 'hog', 'sentiment'])
            .describe('\* `llm_judge` - LLM as a judge\n\* `hog` - Hog\n\* `sentiment` - Sentiment analysis')
            .describe(
                "'llm_judge' uses an LLM to score outputs against a prompt; 'hog' runs deterministic Hog code; 'sentiment' classifies user-message sentiment (trained on English, so use 'llm_judge' for multilingual agents).\n\n\* `llm_judge` - LLM as a judge\n\* `hog` - Hog\n\* `sentiment` - Sentiment analysis"
            ),
        evaluation_config: zod
            .union([
                zod.object({
                    prompt: zod
                        .string()
                        .min(1)
                        .describe('Evaluation criteria for the LLM judge. Describe what makes a good vs bad response.'),
                    judge_method: zod
                        .enum(['llm', 'decision'])
                        .nullish()
                        .describe('Judge method. Omit to keep the saved method; null restores automatic routing.'),
                    include_media: zod.boolean().optional().describe('Set to false to judge text only.'),
                    reasoning_level: zod
                        .enum(['minimal', 'low', 'medium', 'high'])
                        .nullish()
                        .describe(
                            "How much the judge model reasons before it answers. Only Anthropic and OpenAI reasoning models with the 'llm' judge method support it. Omit to keep the saved level; null uses the model's default."
                        ),
                }),
                zod.object({
                    source: zod
                        .string()
                        .min(1)
                        .describe(
                            'Hog source code. Return a boolean, finite number, or category keys matching output_type. Categorical single selection accepts one key or a one-item list; multiple selection accepts a list, including []. Return null only for allowed N\/A. Output settings determine which boolean counts as a failure.'
                        ),
                }),
                zod.object({
                    source: zod
                        .enum(['user_messages'])
                        .default(evaluationsCreateBodyEvaluationConfigThreeSourceDefault)
                        .describe(
                            "Classify sentiment from user messages in the generation input. The classifier is trained on English, so labels are unreliable for other languages; use an 'llm_judge' evaluation for multilingual agents."
                        ),
                }),
            ])
            .optional()
            .describe(
                "Configuration dict. For 'llm_judge': {prompt}; for 'hog': {source}; for 'sentiment': {source: 'user_messages'}."
            ),
        output_type: zod
            .enum(['boolean', 'numeric', 'categorical', 'sentiment'])
            .describe(
                '\* `boolean` - Boolean (Pass\/Fail)\n\* `numeric` - Numeric\n\* `categorical` - Categorical\n\* `sentiment` - Sentiment'
            )
            .describe(
                "Output format: 'boolean', 'numeric' for a finite score, 'categorical' for category keys, or 'sentiment' for sentiment analysis.\n\n\* `boolean` - Boolean (Pass\/Fail)\n\* `numeric` - Numeric\n\* `categorical` - Categorical\n\* `sentiment` - Sentiment"
            ),
        output_config: zod
            .object({
                allows_na: zod
                    .boolean()
                    .optional()
                    .describe('Whether the evaluation can return N\/A for non-applicable generations.'),
                true_is_failure: zod
                    .boolean()
                    .optional()
                    .describe(
                        'Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass\/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail.'
                    ),
                decision_threshold: zod
                    .number()
                    .min(evaluationsCreateBodyOutputConfigDecisionThresholdMin)
                    .max(evaluationsCreateBodyOutputConfigDecisionThresholdMax)
                    .nullish()
                    .describe(
                        'Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.'
                    ),
                min: zod
                    .number()
                    .nullish()
                    .describe(
                        'Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.'
                    ),
                max: zod
                    .number()
                    .nullish()
                    .describe(
                        'Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.'
                    ),
                step: zod
                    .number()
                    .gt(evaluationsCreateBodyOutputConfigStepExclusiveMin)
                    .nullish()
                    .describe('Optional positive input increment. Does not round evaluation results.'),
                options: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .min(1)
                                .max(evaluationsCreateBodyOutputConfigOptionsItemKeyMax)
                                .regex(evaluationsCreateBodyOutputConfigOptionsItemKeyRegExp)
                                .describe('Stable category key.'),
                            label: zod
                                .string()
                                .min(1)
                                .max(evaluationsCreateBodyOutputConfigOptionsItemLabelMax)
                                .describe('Category display label.'),
                        })
                    )
                    .min(1)
                    .max(evaluationsCreateBodyOutputConfigOptionsMax)
                    .optional()
                    .describe(
                        'Categorical output options. Keys identify stored results; labels are displayed to users.'
                    ),
                selection_mode: zod
                    .enum(['single', 'multiple'])
                    .optional()
                    .describe(
                        'Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.'
                    ),
                passing_rule: zod
                    .union([
                        zod.object({
                            operator: zod
                                .enum(['gte', 'lte'])
                                .describe('Pass at or above (gte), or at or below (lte), the threshold.'),
                            threshold: zod
                                .number()
                                .describe('Finite passing threshold within any configured score bounds.'),
                        }),
                        zod.object({
                            categories: zod
                                .array(zod.string())
                                .describe(
                                    'Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.'
                    ),
            })
            .optional()
            .describe(
                "Output config. For 'boolean' output_type: {allows_na} to permit N\/A results, and {true_is_failure} to declare that a true result means the evaluation found a problem. For boolean decision-model judges, decision_threshold is a probability from 0 to 1 (default 0.5). For 'numeric': only min\/max\/step, allows_na, and passing_rule {operator: 'gte'|'lte', threshold}. For 'categorical': options [{key, label}], selection_mode (single or multiple), allows_na, and optional passing_rule {categories: [key]}. Do not send true_is_failure for numeric or categorical output. For 'sentiment': {}."
            ),
        conditions: zod
            .array(
                zod
                    .object({
                        id: zod
                            .string()
                            .max(evaluationsCreateBodyConditionsItemIdMax)
                            .describe('Stable identifier for this condition set.'),
                        rollout_percentage: zod
                            .number()
                            .min(evaluationsCreateBodyConditionsItemRolloutPercentageMin)
                            .max(evaluationsCreateBodyConditionsItemRolloutPercentageMax)
                            .default(evaluationsCreateBodyConditionsItemRolloutPercentageDefault)
                            .describe(
                                'Percentage (0-100) of matching events to sample for this evaluation. Defaults to 100.'
                            ),
                        properties: zod
                            .array(zod.record(zod.string(), zod.unknown()))
                            .optional()
                            .describe(
                                'Property filters (event or person) that scope which generations match this condition set.'
                            ),
                    })
                    .describe('A trigger condition set controlling which generations an evaluation runs on.')
            )
            .optional()
            .describe(
                'Trigger conditions that filter which events are evaluated. OR between condition sets, AND within each. Each set is {id, rollout_percentage, properties[]} — `rollout_percentage` (0-100, defaults to 100) is the sampling field the dispatcher reads.'
            ),
        target: zod
            .enum(['generation', 'trace', 'session'])
            .describe('\* `generation` - Generation\n\* `trace` - Trace\n\* `session` - Session')
            .optional()
            .describe(
                "What the evaluation runs on. 'generation' evaluates each matching $ai_generation event individually. 'trace' evaluates the whole trace once and 'session' the whole $ai_session_id session once: the first matching generation schedules a run that waits for the unit to settle, then evaluates all of its events together. Condition filters still match individual generations — a unit is evaluated when any of its generations matches, and sampling applies per unit. A 'session' evaluation only fires for generations that carry $ai_session_id. When and how the run fires is controlled by target_config's settle strategy.\n\n\* `generation` - Generation\n\* `trace` - Trace\n\* `session` - Session"
            ),
        target_config: zod
            .object({
                strategy: zod
                    .enum(['fixed_window', 'inactivity'])
                    .optional()
                    .describe(
                        "'fixed_window' waits a fixed window after the first matching generation, then evaluates. 'inactivity' evaluates once the unit has had no new activity for the quiet period. Omit it to use the target's default: 'fixed_window' for 'trace', 'inactivity' for 'session'."
                    ),
                window_seconds: zod
                    .number()
                    .min(evaluationsCreateBodyTargetConfigWindowSecondsMin)
                    .max(evaluationsCreateBodyTargetConfigWindowSecondsMax)
                    .optional()
                    .describe(
                        "fixed_window only. Seconds to wait after the first matching generation before evaluating the whole unit. Captured when the run is scheduled — editing it does not change runs already in flight. The accepted range depends on `target`: 10–7200 for 'trace', 10–604800 for 'session'. The default also depends on `target`; see the field-level help_text."
                    ),
                quiet_period_seconds: zod
                    .number()
                    .min(evaluationsCreateBodyTargetConfigQuietPeriodSecondsMin)
                    .max(evaluationsCreateBodyTargetConfigQuietPeriodSecondsMax)
                    .optional()
                    .describe(
                        "inactivity only. Seconds without new activity before the unit counts as settled. The accepted range depends on `target`: 10–1800 for 'trace', 10–86400 for 'session'. The default also depends on `target`; see the field-level help_text."
                    ),
                max_age_seconds: zod
                    .number()
                    .min(evaluationsCreateBodyTargetConfigMaxAgeSecondsMin)
                    .max(evaluationsCreateBodyTargetConfigMaxAgeSecondsMax)
                    .optional()
                    .describe(
                        "inactivity only. Hard cap in seconds on the total wait from the first matching generation, even if the unit stays active. Must be at least quiet_period_seconds. The accepted range depends on `target`: 60–7200 for 'trace', 60–604800 for 'session'. The default also depends on `target`; see the field-level help_text."
                    ),
            })
            .optional()
            .describe(
                "Target-specific config. Send {} or omit it for 'generation'. For 'trace' and 'session' targets: a settle config, either 'fixed_window' {window_seconds} or 'inactivity' {quiet_period_seconds, max_age_seconds}. Omit `strategy` to use the target's default. The server fills in any other field you omit, using per-target defaults, and the accepted bounds also depend on `target`."
            ),
        model_configuration: zod
            .union([
                zod
                    .object({
                        provider: zod
                            .enum([
                                'openai',
                                'anthropic',
                                'gemini',
                                'openrouter',
                                'fireworks',
                                'azure_openai',
                                'together_ai',
                                'minimax',
                                'system_one',
                                'openai_compatible',
                            ])
                            .describe(
                                '\* `openai` - Openai\n\* `anthropic` - Anthropic\n\* `gemini` - Gemini\n\* `openrouter` - Openrouter\n\* `fireworks` - Fireworks\n\* `azure_openai` - Azure OpenAI\n\* `together_ai` - Together AI\n\* `minimax` - MiniMax\n\* `system_one` - System One\n\* `openai_compatible` - OpenAI-compatible'
                            ),
                        model: zod.string().max(evaluationsCreateBodyModelConfigurationOneModelMax),
                        provider_key_id: zod
                            .string()
                            .nullish()
                            .describe(
                                'Optional team provider key to run this evaluation with; it must use the same provider. May be null when no key is pinned or after the selected key is removed.'
                            ),
                        provider_key_name: zod.string().nullish(),
                    })
                    .describe('Nested serializer for model configuration.'),
                zod.null(),
            ])
            .optional()
            .describe(
                'Provider and model for an llm_judge evaluation. Required when creating or switching to llm_judge. To add or replace a model, provide both provider and model. On an existing configured llm_judge, omit this field to keep the current model; null is rejected. When switching an llm_judge to hog or sentiment, set this field to null. Legacy llm_judge evaluations without a model remain editable without adding one. The nested provider_key_id may be null.'
            ),
        deleted: zod.boolean().optional().describe('Set to true to soft-delete the evaluation.'),
    })
    .describe('An evaluation that scores LLM generations, traces, or sessions.')

/**
 * Historical runs of one evaluation over a closed time window (nested under an evaluation).
 */
export const EvaluationsBackfillsListParams = () => zod.object({
    evaluation_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const EvaluationsBackfillsListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

/**
 * Create a backfill: freeze the conditions, count the units, start the walk.
 */
export const EvaluationsBackfillsCreateParams = () => zod.object({
    evaluation_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationsBackfillsCreateBodyConditionsItemIdMax = 100

export const evaluationsBackfillsCreateBodyConditionsItemRolloutPercentageDefault = 100
export const evaluationsBackfillsCreateBodyConditionsItemRolloutPercentageMin = 0
export const evaluationsBackfillsCreateBodyConditionsItemRolloutPercentageMax = 100

export const evaluationsBackfillsCreateBodyRerunExistingDefault = false

export const EvaluationsBackfillsCreateBody = () => zod.object({
    window_start: zod.iso.datetime({ offset: true }).describe('Inclusive start of the window, by unit timestamp.'),
    window_end: zod.iso
        .datetime({ offset: true })
        .describe('Exclusive end of the window. Values in the future are clamped to now.'),
    conditions: zod
        .array(
            zod
                .object({
                    id: zod
                        .string()
                        .max(evaluationsBackfillsCreateBodyConditionsItemIdMax)
                        .describe('Stable identifier for this condition set.'),
                    rollout_percentage: zod
                        .number()
                        .min(evaluationsBackfillsCreateBodyConditionsItemRolloutPercentageMin)
                        .max(evaluationsBackfillsCreateBodyConditionsItemRolloutPercentageMax)
                        .default(evaluationsBackfillsCreateBodyConditionsItemRolloutPercentageDefault)
                        .describe(
                            'Percentage (0-100) of matching events to sample for this evaluation. Defaults to 100.'
                        ),
                    properties: zod
                        .array(zod.record(zod.string(), zod.unknown()))
                        .optional()
                        .describe(
                            'Property filters (event or person) that scope which generations match this condition set.'
                        ),
                })
                .describe('A trigger condition set controlling which generations an evaluation runs on.')
        )
        .optional()
        .describe("Condition sets to match. Defaults to the evaluation's own condition sets."),
    rerun_existing: zod
        .boolean()
        .default(evaluationsBackfillsCreateBodyRerunExistingDefault)
        .describe('Evaluate units again even when this evaluation already has a result for them.'),
})

/**
 * Historical runs of one evaluation over a closed time window (nested under an evaluation).
 */
export const EvaluationsBackfillsRetrieveParams = () => zod.object({
    evaluation_id: zod.string(),
    id: zod.string().describe('A UUID string identifying this evaluation backfill.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Stop a running backfill. Evaluations already dispatched still finish.
 */
export const EvaluationsBackfillsCancelCreateParams = () => zod.object({
    evaluation_id: zod.string(),
    id: zod.string().describe('A UUID string identifying this evaluation backfill.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Count what a backfill over the given window would evaluate, without creating one.
 */
export const EvaluationsBackfillsEstimateCreateParams = () => zod.object({
    evaluation_id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationsBackfillsEstimateCreateBodyConditionsItemIdMax = 100

export const evaluationsBackfillsEstimateCreateBodyConditionsItemRolloutPercentageDefault = 100
export const evaluationsBackfillsEstimateCreateBodyConditionsItemRolloutPercentageMin = 0
export const evaluationsBackfillsEstimateCreateBodyConditionsItemRolloutPercentageMax = 100

export const evaluationsBackfillsEstimateCreateBodyRerunExistingDefault = false

export const EvaluationsBackfillsEstimateCreateBody = () => zod.object({
    window_start: zod.iso.datetime({ offset: true }).describe('Inclusive start of the window, by unit timestamp.'),
    window_end: zod.iso
        .datetime({ offset: true })
        .describe('Exclusive end of the window. Values in the future are clamped to now.'),
    conditions: zod
        .array(
            zod
                .object({
                    id: zod
                        .string()
                        .max(evaluationsBackfillsEstimateCreateBodyConditionsItemIdMax)
                        .describe('Stable identifier for this condition set.'),
                    rollout_percentage: zod
                        .number()
                        .min(evaluationsBackfillsEstimateCreateBodyConditionsItemRolloutPercentageMin)
                        .max(evaluationsBackfillsEstimateCreateBodyConditionsItemRolloutPercentageMax)
                        .default(evaluationsBackfillsEstimateCreateBodyConditionsItemRolloutPercentageDefault)
                        .describe(
                            'Percentage (0-100) of matching events to sample for this evaluation. Defaults to 100.'
                        ),
                    properties: zod
                        .array(zod.record(zod.string(), zod.unknown()))
                        .optional()
                        .describe(
                            'Property filters (event or person) that scope which generations match this condition set.'
                        ),
                })
                .describe('A trigger condition set controlling which generations an evaluation runs on.')
        )
        .optional()
        .describe("Condition sets to match. Defaults to the evaluation's own condition sets."),
    rerun_existing: zod
        .boolean()
        .default(evaluationsBackfillsEstimateCreateBodyRerunExistingDefault)
        .describe('Evaluate units again even when this evaluation already has a result for them.'),
})

export const EvaluationsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const EvaluationsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationsPartialUpdateBodyNameMax = 400

export const evaluationsPartialUpdateBodyEvaluationConfigThreeSourceDefault = `user_messages`
export const evaluationsPartialUpdateBodyOutputConfigDecisionThresholdMin = 0
export const evaluationsPartialUpdateBodyOutputConfigDecisionThresholdMax = 1

export const evaluationsPartialUpdateBodyOutputConfigStepExclusiveMin = 0

export const evaluationsPartialUpdateBodyOutputConfigOptionsItemKeyMax = 128

export const evaluationsPartialUpdateBodyOutputConfigOptionsItemKeyRegExp = new RegExp('^[a-z0-9]+(?:[_-][a-z0-9]+)\*$')
export const evaluationsPartialUpdateBodyOutputConfigOptionsItemLabelMax = 256

export const evaluationsPartialUpdateBodyOutputConfigOptionsMax = 100

export const evaluationsPartialUpdateBodyConditionsItemIdMax = 100

export const evaluationsPartialUpdateBodyConditionsItemRolloutPercentageDefault = 100
export const evaluationsPartialUpdateBodyConditionsItemRolloutPercentageMin = 0
export const evaluationsPartialUpdateBodyConditionsItemRolloutPercentageMax = 100

export const evaluationsPartialUpdateBodyTargetConfigWindowSecondsMin = 10
export const evaluationsPartialUpdateBodyTargetConfigWindowSecondsMax = 604800

export const evaluationsPartialUpdateBodyTargetConfigQuietPeriodSecondsMin = 10
export const evaluationsPartialUpdateBodyTargetConfigQuietPeriodSecondsMax = 86400

export const evaluationsPartialUpdateBodyTargetConfigMaxAgeSecondsMin = 60
export const evaluationsPartialUpdateBodyTargetConfigMaxAgeSecondsMax = 604800

export const evaluationsPartialUpdateBodyModelConfigurationOneModelMax = 100

export const EvaluationsPartialUpdateBody = () => zod
    .object({
        name: zod.string().max(evaluationsPartialUpdateBodyNameMax).optional().describe('Name of the evaluation.'),
        description: zod.string().optional().describe('Optional description of what this evaluation checks.'),
        directory_id: zod
            .string()
            .nullish()
            .describe('Directory containing the evaluation. Pass null to move the evaluation to the top level.'),
        enabled: zod
            .boolean()
            .optional()
            .describe('Whether the evaluation runs automatically on new $ai_generation events.'),
        evaluation_type: zod
            .enum(['llm_judge', 'hog', 'sentiment'])
            .describe('\* `llm_judge` - LLM as a judge\n\* `hog` - Hog\n\* `sentiment` - Sentiment analysis')
            .optional()
            .describe(
                "'llm_judge' uses an LLM to score outputs against a prompt; 'hog' runs deterministic Hog code; 'sentiment' classifies user-message sentiment (trained on English, so use 'llm_judge' for multilingual agents).\n\n\* `llm_judge` - LLM as a judge\n\* `hog` - Hog\n\* `sentiment` - Sentiment analysis"
            ),
        evaluation_config: zod
            .union([
                zod.object({
                    prompt: zod
                        .string()
                        .min(1)
                        .describe('Evaluation criteria for the LLM judge. Describe what makes a good vs bad response.'),
                    judge_method: zod
                        .enum(['llm', 'decision'])
                        .nullish()
                        .describe('Judge method. Omit to keep the saved method; null restores automatic routing.'),
                    include_media: zod.boolean().optional().describe('Set to false to judge text only.'),
                    reasoning_level: zod
                        .enum(['minimal', 'low', 'medium', 'high'])
                        .nullish()
                        .describe(
                            "How much the judge model reasons before it answers. Only Anthropic and OpenAI reasoning models with the 'llm' judge method support it. Omit to keep the saved level; null uses the model's default."
                        ),
                }),
                zod.object({
                    source: zod
                        .string()
                        .min(1)
                        .describe(
                            'Hog source code. Return a boolean, finite number, or category keys matching output_type. Categorical single selection accepts one key or a one-item list; multiple selection accepts a list, including []. Return null only for allowed N\/A. Output settings determine which boolean counts as a failure.'
                        ),
                }),
                zod.object({
                    source: zod
                        .enum(['user_messages'])
                        .default(evaluationsPartialUpdateBodyEvaluationConfigThreeSourceDefault)
                        .describe(
                            "Classify sentiment from user messages in the generation input. The classifier is trained on English, so labels are unreliable for other languages; use an 'llm_judge' evaluation for multilingual agents."
                        ),
                }),
            ])
            .optional()
            .describe(
                "Configuration dict. For 'llm_judge': {prompt}; for 'hog': {source}; for 'sentiment': {source: 'user_messages'}."
            ),
        output_type: zod
            .enum(['boolean', 'numeric', 'categorical', 'sentiment'])
            .describe(
                '\* `boolean` - Boolean (Pass\/Fail)\n\* `numeric` - Numeric\n\* `categorical` - Categorical\n\* `sentiment` - Sentiment'
            )
            .optional()
            .describe(
                "Output format: 'boolean', 'numeric' for a finite score, 'categorical' for category keys, or 'sentiment' for sentiment analysis.\n\n\* `boolean` - Boolean (Pass\/Fail)\n\* `numeric` - Numeric\n\* `categorical` - Categorical\n\* `sentiment` - Sentiment"
            ),
        output_config: zod
            .object({
                allows_na: zod
                    .boolean()
                    .optional()
                    .describe('Whether the evaluation can return N\/A for non-applicable generations.'),
                true_is_failure: zod
                    .boolean()
                    .optional()
                    .describe(
                        'Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass\/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail.'
                    ),
                decision_threshold: zod
                    .number()
                    .min(evaluationsPartialUpdateBodyOutputConfigDecisionThresholdMin)
                    .max(evaluationsPartialUpdateBodyOutputConfigDecisionThresholdMax)
                    .nullish()
                    .describe(
                        'Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.'
                    ),
                min: zod
                    .number()
                    .nullish()
                    .describe(
                        'Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.'
                    ),
                max: zod
                    .number()
                    .nullish()
                    .describe(
                        'Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.'
                    ),
                step: zod
                    .number()
                    .gt(evaluationsPartialUpdateBodyOutputConfigStepExclusiveMin)
                    .nullish()
                    .describe('Optional positive input increment. Does not round evaluation results.'),
                options: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .min(1)
                                .max(evaluationsPartialUpdateBodyOutputConfigOptionsItemKeyMax)
                                .regex(evaluationsPartialUpdateBodyOutputConfigOptionsItemKeyRegExp)
                                .describe('Stable category key.'),
                            label: zod
                                .string()
                                .min(1)
                                .max(evaluationsPartialUpdateBodyOutputConfigOptionsItemLabelMax)
                                .describe('Category display label.'),
                        })
                    )
                    .min(1)
                    .max(evaluationsPartialUpdateBodyOutputConfigOptionsMax)
                    .optional()
                    .describe(
                        'Categorical output options. Keys identify stored results; labels are displayed to users.'
                    ),
                selection_mode: zod
                    .enum(['single', 'multiple'])
                    .optional()
                    .describe(
                        'Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.'
                    ),
                passing_rule: zod
                    .union([
                        zod.object({
                            operator: zod
                                .enum(['gte', 'lte'])
                                .describe('Pass at or above (gte), or at or below (lte), the threshold.'),
                            threshold: zod
                                .number()
                                .describe('Finite passing threshold within any configured score bounds.'),
                        }),
                        zod.object({
                            categories: zod
                                .array(zod.string())
                                .describe(
                                    'Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.'
                    ),
            })
            .optional()
            .describe(
                "Output config. For 'boolean' output_type: {allows_na} to permit N\/A results, and {true_is_failure} to declare that a true result means the evaluation found a problem. For boolean decision-model judges, decision_threshold is a probability from 0 to 1 (default 0.5). For 'numeric': only min\/max\/step, allows_na, and passing_rule {operator: 'gte'|'lte', threshold}. For 'categorical': options [{key, label}], selection_mode (single or multiple), allows_na, and optional passing_rule {categories: [key]}. Do not send true_is_failure for numeric or categorical output. For 'sentiment': {}."
            ),
        conditions: zod
            .array(
                zod
                    .object({
                        id: zod
                            .string()
                            .max(evaluationsPartialUpdateBodyConditionsItemIdMax)
                            .describe('Stable identifier for this condition set.'),
                        rollout_percentage: zod
                            .number()
                            .min(evaluationsPartialUpdateBodyConditionsItemRolloutPercentageMin)
                            .max(evaluationsPartialUpdateBodyConditionsItemRolloutPercentageMax)
                            .default(evaluationsPartialUpdateBodyConditionsItemRolloutPercentageDefault)
                            .describe(
                                'Percentage (0-100) of matching events to sample for this evaluation. Defaults to 100.'
                            ),
                        properties: zod
                            .array(zod.record(zod.string(), zod.unknown()))
                            .optional()
                            .describe(
                                'Property filters (event or person) that scope which generations match this condition set.'
                            ),
                    })
                    .describe('A trigger condition set controlling which generations an evaluation runs on.')
            )
            .optional()
            .describe(
                'Trigger conditions that filter which events are evaluated. OR between condition sets, AND within each. Each set is {id, rollout_percentage, properties[]} — `rollout_percentage` (0-100, defaults to 100) is the sampling field the dispatcher reads.'
            ),
        target: zod
            .enum(['generation', 'trace', 'session'])
            .describe('\* `generation` - Generation\n\* `trace` - Trace\n\* `session` - Session')
            .optional()
            .describe(
                "What the evaluation runs on. 'generation' evaluates each matching $ai_generation event individually. 'trace' evaluates the whole trace once and 'session' the whole $ai_session_id session once: the first matching generation schedules a run that waits for the unit to settle, then evaluates all of its events together. Condition filters still match individual generations — a unit is evaluated when any of its generations matches, and sampling applies per unit. A 'session' evaluation only fires for generations that carry $ai_session_id. When and how the run fires is controlled by target_config's settle strategy.\n\n\* `generation` - Generation\n\* `trace` - Trace\n\* `session` - Session"
            ),
        target_config: zod
            .object({
                strategy: zod
                    .enum(['fixed_window', 'inactivity'])
                    .optional()
                    .describe(
                        "'fixed_window' waits a fixed window after the first matching generation, then evaluates. 'inactivity' evaluates once the unit has had no new activity for the quiet period. Omit it to use the target's default: 'fixed_window' for 'trace', 'inactivity' for 'session'."
                    ),
                window_seconds: zod
                    .number()
                    .min(evaluationsPartialUpdateBodyTargetConfigWindowSecondsMin)
                    .max(evaluationsPartialUpdateBodyTargetConfigWindowSecondsMax)
                    .optional()
                    .describe(
                        "fixed_window only. Seconds to wait after the first matching generation before evaluating the whole unit. Captured when the run is scheduled — editing it does not change runs already in flight. The accepted range depends on `target`: 10–7200 for 'trace', 10–604800 for 'session'. The default also depends on `target`; see the field-level help_text."
                    ),
                quiet_period_seconds: zod
                    .number()
                    .min(evaluationsPartialUpdateBodyTargetConfigQuietPeriodSecondsMin)
                    .max(evaluationsPartialUpdateBodyTargetConfigQuietPeriodSecondsMax)
                    .optional()
                    .describe(
                        "inactivity only. Seconds without new activity before the unit counts as settled. The accepted range depends on `target`: 10–1800 for 'trace', 10–86400 for 'session'. The default also depends on `target`; see the field-level help_text."
                    ),
                max_age_seconds: zod
                    .number()
                    .min(evaluationsPartialUpdateBodyTargetConfigMaxAgeSecondsMin)
                    .max(evaluationsPartialUpdateBodyTargetConfigMaxAgeSecondsMax)
                    .optional()
                    .describe(
                        "inactivity only. Hard cap in seconds on the total wait from the first matching generation, even if the unit stays active. Must be at least quiet_period_seconds. The accepted range depends on `target`: 60–7200 for 'trace', 60–604800 for 'session'. The default also depends on `target`; see the field-level help_text."
                    ),
            })
            .optional()
            .describe(
                "Target-specific config. Send {} or omit it for 'generation'. For 'trace' and 'session' targets: a settle config, either 'fixed_window' {window_seconds} or 'inactivity' {quiet_period_seconds, max_age_seconds}. Omit `strategy` to use the target's default. The server fills in any other field you omit, using per-target defaults, and the accepted bounds also depend on `target`."
            ),
        model_configuration: zod
            .union([
                zod
                    .object({
                        provider: zod
                            .enum([
                                'openai',
                                'anthropic',
                                'gemini',
                                'openrouter',
                                'fireworks',
                                'azure_openai',
                                'together_ai',
                                'minimax',
                                'system_one',
                                'openai_compatible',
                            ])
                            .describe(
                                '\* `openai` - Openai\n\* `anthropic` - Anthropic\n\* `gemini` - Gemini\n\* `openrouter` - Openrouter\n\* `fireworks` - Fireworks\n\* `azure_openai` - Azure OpenAI\n\* `together_ai` - Together AI\n\* `minimax` - MiniMax\n\* `system_one` - System One\n\* `openai_compatible` - OpenAI-compatible'
                            ),
                        model: zod.string().max(evaluationsPartialUpdateBodyModelConfigurationOneModelMax),
                        provider_key_id: zod
                            .string()
                            .nullish()
                            .describe(
                                'Optional team provider key to run this evaluation with; it must use the same provider. May be null when no key is pinned or after the selected key is removed.'
                            ),
                        provider_key_name: zod.string().nullish(),
                    })
                    .describe('Nested serializer for model configuration.'),
                zod.null(),
            ])
            .optional()
            .describe(
                'Provider and model for an llm_judge evaluation. Required when creating or switching to llm_judge. To add or replace a model, provide both provider and model. On an existing configured llm_judge, omit this field to keep the current model; null is rejected. When switching an llm_judge to hog or sentiment, set this field to null. Legacy llm_judge evaluations without a model remain editable without adding one. The nested provider_key_id may be null.'
            ),
        deleted: zod.boolean().optional().describe('Set to true to soft-delete the evaluation.'),
    })
    .describe('An evaluation that scores LLM generations, traces, or sessions.')

/**
 * Hard delete of this model is not allowed. Use a patch API call to set "deleted" to true
 */
export const EvaluationsDestroyParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Test Hog evaluation code against sample events without saving.
 */
export const EvaluationsTestHogCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationsTestHogCreateBodyConditionsItemIdMax = 100

export const evaluationsTestHogCreateBodyConditionsItemRolloutPercentageDefault = 100
export const evaluationsTestHogCreateBodyConditionsItemRolloutPercentageMin = 0
export const evaluationsTestHogCreateBodyConditionsItemRolloutPercentageMax = 100

export const evaluationsTestHogCreateBodyTargetDefault = `generation`
export const evaluationsTestHogCreateBodyTargetConfigOneWindowSecondsMin = 10
export const evaluationsTestHogCreateBodyTargetConfigOneWindowSecondsMax = 604800

export const evaluationsTestHogCreateBodyTargetConfigOneQuietPeriodSecondsMin = 10
export const evaluationsTestHogCreateBodyTargetConfigOneQuietPeriodSecondsMax = 86400

export const evaluationsTestHogCreateBodyOutputTypeDefault = `boolean`
export const evaluationsTestHogCreateBodyOutputConfigDecisionThresholdMin = 0
export const evaluationsTestHogCreateBodyOutputConfigDecisionThresholdMax = 1

export const evaluationsTestHogCreateBodyOutputConfigStepExclusiveMin = 0

export const evaluationsTestHogCreateBodyOutputConfigOptionsItemKeyMax = 128

export const evaluationsTestHogCreateBodyOutputConfigOptionsItemKeyRegExp = new RegExp('^[a-z0-9]+(?:[_-][a-z0-9]+)\*$')
export const evaluationsTestHogCreateBodyOutputConfigOptionsItemLabelMax = 256

export const evaluationsTestHogCreateBodyOutputConfigOptionsMax = 100

export const evaluationsTestHogCreateBodySampleCountDefault = 5
export const evaluationsTestHogCreateBodySampleCountMax = 10

export const evaluationsTestHogCreateBodyAllowsNaDefault = false
export const evaluationsTestHogCreateBodySampleIdsItemMax = 400

export const evaluationsTestHogCreateBodySampleIdsMax = 10

export const EvaluationsTestHogCreateBody = () => zod
    .object({
        conditions: zod
            .array(
                zod
                    .object({
                        id: zod
                            .string()
                            .max(evaluationsTestHogCreateBodyConditionsItemIdMax)
                            .optional()
                            .describe('Identifier of this condition set, if any.'),
                        rollout_percentage: zod
                            .number()
                            .min(evaluationsTestHogCreateBodyConditionsItemRolloutPercentageMin)
                            .max(evaluationsTestHogCreateBodyConditionsItemRolloutPercentageMax)
                            .default(evaluationsTestHogCreateBodyConditionsItemRolloutPercentageDefault)
                            .describe(
                                'Percentage (0-100) of matching events to sample for this evaluation. Defaults to 100.'
                            ),
                        properties: zod
                            .array(zod.record(zod.string(), zod.unknown()))
                            .optional()
                            .describe(
                                'Property filters (event or person) that scope which generations match this condition set.'
                            ),
                    })
                    .describe('A trigger condition set, as on an evaluation. The id is optional here.')
            )
            .optional()
            .describe('Optional trigger conditions to filter which events are sampled.'),
        target: zod
            .enum(['generation', 'trace', 'session'])
            .describe('\* `generation` - Generation\n\* `trace` - Trace\n\* `session` - Session')
            .default(evaluationsTestHogCreateBodyTargetDefault)
            .describe(
                "What the evaluation runs against: 'generation' samples individual generations, 'trace' samples whole traces, and 'session' samples whole sessions that have gone quiet. Each target runs against the same globals it would run against online.\n\n\* `generation` - Generation\n\* `trace` - Trace\n\* `session` - Session"
            ),
        target_config: zod
            .object({
                strategy: zod
                    .enum(['fixed_window', 'inactivity'])
                    .describe('\* `fixed_window` - Fixed window\n\* `inactivity` - Inactivity')
                    .optional()
                    .describe(
                        "The evaluation's settle strategy. A session evaluation with a fixed window is previewed on sessions that have been quiet for `window_seconds`, otherwise for `quiet_period_seconds`.\n\n\* `fixed_window` - Fixed window\n\* `inactivity` - Inactivity"
                    ),
                window_seconds: zod
                    .number()
                    .min(evaluationsTestHogCreateBodyTargetConfigOneWindowSecondsMin)
                    .max(evaluationsTestHogCreateBodyTargetConfigOneWindowSecondsMax)
                    .optional()
                    .describe('Aggregation window in seconds. A trace preview defaults to 1800 and uses at most 7200.'),
                quiet_period_seconds: zod
                    .number()
                    .min(evaluationsTestHogCreateBodyTargetConfigOneQuietPeriodSecondsMin)
                    .max(evaluationsTestHogCreateBodyTargetConfigOneQuietPeriodSecondsMax)
                    .optional()
                    .describe(
                        'For session samples: only sessions with no activity for this long are previewed, matching when a session evaluation would actually run. Defaults to 3600.'
                    ),
            })
            .describe("The evaluation's own `target_config` works here, so a client sends it as it is.")
            .optional()
            .describe('Target-specific preview settings. For a trace target, set window_seconds between 10 and 7200.'),
        output_type: zod
            .enum(['boolean', 'numeric', 'categorical'])
            .describe('\* `boolean` - Boolean (Pass\/Fail)\n\* `numeric` - Numeric\n\* `categorical` - Categorical')
            .default(evaluationsTestHogCreateBodyOutputTypeDefault)
            .describe(
                'Expected output: boolean, numeric, or categorical. Sentiment is not supported by Hog.\n\n\* `boolean` - Boolean (Pass\/Fail)\n\* `numeric` - Numeric\n\* `categorical` - Categorical'
            ),
        output_config: zod
            .object({
                allows_na: zod
                    .boolean()
                    .optional()
                    .describe('Whether the evaluation can return N\/A for non-applicable generations.'),
                true_is_failure: zod
                    .boolean()
                    .optional()
                    .describe(
                        'Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass\/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail.'
                    ),
                decision_threshold: zod
                    .number()
                    .min(evaluationsTestHogCreateBodyOutputConfigDecisionThresholdMin)
                    .max(evaluationsTestHogCreateBodyOutputConfigDecisionThresholdMax)
                    .nullish()
                    .describe(
                        'Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.'
                    ),
                min: zod
                    .number()
                    .nullish()
                    .describe(
                        'Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.'
                    ),
                max: zod
                    .number()
                    .nullish()
                    .describe(
                        'Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.'
                    ),
                step: zod
                    .number()
                    .gt(evaluationsTestHogCreateBodyOutputConfigStepExclusiveMin)
                    .nullish()
                    .describe('Optional positive input increment. Does not round evaluation results.'),
                options: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .min(1)
                                .max(evaluationsTestHogCreateBodyOutputConfigOptionsItemKeyMax)
                                .regex(evaluationsTestHogCreateBodyOutputConfigOptionsItemKeyRegExp)
                                .describe('Stable category key.'),
                            label: zod
                                .string()
                                .min(1)
                                .max(evaluationsTestHogCreateBodyOutputConfigOptionsItemLabelMax)
                                .describe('Category display label.'),
                        })
                    )
                    .min(1)
                    .max(evaluationsTestHogCreateBodyOutputConfigOptionsMax)
                    .optional()
                    .describe(
                        'Categorical output options. Keys identify stored results; labels are displayed to users.'
                    ),
                selection_mode: zod
                    .enum(['single', 'multiple'])
                    .optional()
                    .describe(
                        'Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.'
                    ),
                passing_rule: zod
                    .union([
                        zod.object({
                            operator: zod
                                .enum(['gte', 'lte'])
                                .describe('Pass at or above (gte), or at or below (lte), the threshold.'),
                            threshold: zod
                                .number()
                                .describe('Finite passing threshold within any configured score bounds.'),
                        }),
                        zod.object({
                            categories: zod
                                .array(zod.string())
                                .describe(
                                    'Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.'
                    ),
            })
            .optional()
            .describe('Output settings used to validate the preview, including bounds, categories, and allows_na.'),
        source: zod
            .string()
            .min(1)
            .describe(
                'Hog source code to test. Return a boolean, finite number, or category keys matching output_type. Categorical single selection accepts one key or a one-item list; multiple selection accepts a list, including []. Return null only for allowed N\/A. Output settings determine which boolean counts as a failure.'
            ),
        sample_count: zod
            .number()
            .min(1)
            .max(evaluationsTestHogCreateBodySampleCountMax)
            .default(evaluationsTestHogCreateBodySampleCountDefault)
            .describe('Number of recent $ai_generation events to test against (1–10, default 5).'),
        allows_na: zod
            .boolean()
            .default(evaluationsTestHogCreateBodyAllowsNaDefault)
            .describe('Whether the evaluation can return N\/A for non-applicable generations.'),
        sample_ids: zod
            .array(zod.string().max(evaluationsTestHogCreateBodySampleIdsItemMax))
            .max(evaluationsTestHogCreateBodySampleIdsMax)
            .optional()
            .describe(
                'Test exactly these units instead of sampling: generation event UUIDs, trace IDs, or session IDs, matching `target`. Up to 10, and only units from the last 7 days. Conditions and sampling are ignored for pinned units, and unknown IDs are skipped. A session target tests at most 3 sessions.'
            ),
    })
    .describe("What a preview samples from: the unsaved evaluation's conditions and target.")

/**
 * Run an unsaved LLM judge on a few samples. Saves nothing and emits no results.
 */
export const EvaluationsTestOnSampleCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const evaluationsTestOnSampleCreateBodyConditionsItemIdMax = 100

export const evaluationsTestOnSampleCreateBodyConditionsItemRolloutPercentageDefault = 100
export const evaluationsTestOnSampleCreateBodyConditionsItemRolloutPercentageMin = 0
export const evaluationsTestOnSampleCreateBodyConditionsItemRolloutPercentageMax = 100

export const evaluationsTestOnSampleCreateBodyTargetDefault = `generation`
export const evaluationsTestOnSampleCreateBodyTargetConfigOneWindowSecondsMin = 10
export const evaluationsTestOnSampleCreateBodyTargetConfigOneWindowSecondsMax = 604800

export const evaluationsTestOnSampleCreateBodyTargetConfigOneQuietPeriodSecondsMin = 10
export const evaluationsTestOnSampleCreateBodyTargetConfigOneQuietPeriodSecondsMax = 86400

export const evaluationsTestOnSampleCreateBodyEvaluationConfigThreeSourceDefault = `user_messages`
export const evaluationsTestOnSampleCreateBodyModelConfigurationOneModelMax = 100

export const evaluationsTestOnSampleCreateBodyOutputTypeDefault = `boolean`
export const evaluationsTestOnSampleCreateBodyOutputConfigDecisionThresholdMin = 0
export const evaluationsTestOnSampleCreateBodyOutputConfigDecisionThresholdMax = 1

export const evaluationsTestOnSampleCreateBodyOutputConfigStepExclusiveMin = 0

export const evaluationsTestOnSampleCreateBodyOutputConfigOptionsItemKeyMax = 128

export const evaluationsTestOnSampleCreateBodyOutputConfigOptionsItemKeyRegExp = new RegExp(
    '^[a-z0-9]+(?:[_-][a-z0-9]+)\*$'
)
export const evaluationsTestOnSampleCreateBodyOutputConfigOptionsItemLabelMax = 256

export const evaluationsTestOnSampleCreateBodyOutputConfigOptionsMax = 100

export const evaluationsTestOnSampleCreateBodySampleIdsItemMax = 400

export const evaluationsTestOnSampleCreateBodySampleIdsMax = 3

export const EvaluationsTestOnSampleCreateBody = () => zod
    .object({
        conditions: zod
            .array(
                zod
                    .object({
                        id: zod
                            .string()
                            .max(evaluationsTestOnSampleCreateBodyConditionsItemIdMax)
                            .optional()
                            .describe('Identifier of this condition set, if any.'),
                        rollout_percentage: zod
                            .number()
                            .min(evaluationsTestOnSampleCreateBodyConditionsItemRolloutPercentageMin)
                            .max(evaluationsTestOnSampleCreateBodyConditionsItemRolloutPercentageMax)
                            .default(evaluationsTestOnSampleCreateBodyConditionsItemRolloutPercentageDefault)
                            .describe(
                                'Percentage (0-100) of matching events to sample for this evaluation. Defaults to 100.'
                            ),
                        properties: zod
                            .array(zod.record(zod.string(), zod.unknown()))
                            .optional()
                            .describe(
                                'Property filters (event or person) that scope which generations match this condition set.'
                            ),
                    })
                    .describe('A trigger condition set, as on an evaluation. The id is optional here.')
            )
            .optional()
            .describe('Optional trigger conditions to filter which events are sampled.'),
        target: zod
            .enum(['generation', 'trace', 'session'])
            .describe('\* `generation` - Generation\n\* `trace` - Trace\n\* `session` - Session')
            .default(evaluationsTestOnSampleCreateBodyTargetDefault)
            .describe(
                "What the evaluation runs against: 'generation' samples individual generations, 'trace' samples whole traces, and 'session' samples whole sessions that have gone quiet. Each target runs against the same globals it would run against online.\n\n\* `generation` - Generation\n\* `trace` - Trace\n\* `session` - Session"
            ),
        target_config: zod
            .object({
                strategy: zod
                    .enum(['fixed_window', 'inactivity'])
                    .describe('\* `fixed_window` - Fixed window\n\* `inactivity` - Inactivity')
                    .optional()
                    .describe(
                        "The evaluation's settle strategy. A session evaluation with a fixed window is previewed on sessions that have been quiet for `window_seconds`, otherwise for `quiet_period_seconds`.\n\n\* `fixed_window` - Fixed window\n\* `inactivity` - Inactivity"
                    ),
                window_seconds: zod
                    .number()
                    .min(evaluationsTestOnSampleCreateBodyTargetConfigOneWindowSecondsMin)
                    .max(evaluationsTestOnSampleCreateBodyTargetConfigOneWindowSecondsMax)
                    .optional()
                    .describe('Aggregation window in seconds. A trace preview defaults to 1800 and uses at most 7200.'),
                quiet_period_seconds: zod
                    .number()
                    .min(evaluationsTestOnSampleCreateBodyTargetConfigOneQuietPeriodSecondsMin)
                    .max(evaluationsTestOnSampleCreateBodyTargetConfigOneQuietPeriodSecondsMax)
                    .optional()
                    .describe(
                        'For session samples: only sessions with no activity for this long are previewed, matching when a session evaluation would actually run. Defaults to 3600.'
                    ),
            })
            .describe("The evaluation's own `target_config` works here, so a client sends it as it is.")
            .optional()
            .describe('Target-specific preview settings. For a trace target, set window_seconds between 10 and 7200.'),
        evaluation_type: zod
            .enum(['llm_judge'])
            .describe('\* `llm_judge` - LLM as a judge')
            .describe(
                "'llm_judge' runs the judge, or the decision model, on your own provider key.\n\n\* `llm_judge` - LLM as a judge"
            ),
        evaluation_config: zod
            .union([
                zod.object({
                    prompt: zod
                        .string()
                        .min(1)
                        .describe('Evaluation criteria for the LLM judge. Describe what makes a good vs bad response.'),
                    judge_method: zod
                        .enum(['llm', 'decision'])
                        .nullish()
                        .describe('Judge method. Omit to keep the saved method; null restores automatic routing.'),
                    include_media: zod.boolean().optional().describe('Set to false to judge text only.'),
                    reasoning_level: zod
                        .enum(['minimal', 'low', 'medium', 'high'])
                        .nullish()
                        .describe(
                            "How much the judge model reasons before it answers. Only Anthropic and OpenAI reasoning models with the 'llm' judge method support it. Omit to keep the saved level; null uses the model's default."
                        ),
                }),
                zod.object({
                    source: zod
                        .string()
                        .min(1)
                        .describe(
                            'Hog source code. Return a boolean, finite number, or category keys matching output_type. Categorical single selection accepts one key or a one-item list; multiple selection accepts a list, including []. Return null only for allowed N\/A. Output settings determine which boolean counts as a failure.'
                        ),
                }),
                zod.object({
                    source: zod
                        .enum(['user_messages'])
                        .default(evaluationsTestOnSampleCreateBodyEvaluationConfigThreeSourceDefault)
                        .describe(
                            "Classify sentiment from user messages in the generation input. The classifier is trained on English, so labels are unreliable for other languages; use an 'llm_judge' evaluation for multilingual agents."
                        ),
                }),
            ])
            .describe('Same as on an evaluation: {prompt, judge_method}.'),
        model_configuration: zod
            .union([
                zod
                    .object({
                        provider: zod
                            .enum([
                                'openai',
                                'anthropic',
                                'gemini',
                                'openrouter',
                                'fireworks',
                                'azure_openai',
                                'together_ai',
                                'minimax',
                                'system_one',
                                'openai_compatible',
                            ])
                            .describe(
                                '\* `openai` - Openai\n\* `anthropic` - Anthropic\n\* `gemini` - Gemini\n\* `openrouter` - Openrouter\n\* `fireworks` - Fireworks\n\* `azure_openai` - Azure OpenAI\n\* `together_ai` - Together AI\n\* `minimax` - MiniMax\n\* `system_one` - System One\n\* `openai_compatible` - OpenAI-compatible'
                            ),
                        model: zod.string().max(evaluationsTestOnSampleCreateBodyModelConfigurationOneModelMax),
                        provider_key_id: zod
                            .string()
                            .nullish()
                            .describe(
                                'Optional team provider key to run this evaluation with; it must use the same provider. May be null when no key is pinned or after the selected key is removed.'
                            ),
                        provider_key_name: zod.string().nullish(),
                    })
                    .describe('Nested serializer for model configuration.'),
                zod.null(),
            ])
            .optional()
            .describe('Provider and model for an llm_judge, as on an evaluation. Required for llm_judge.'),
        output_type: zod
            .enum(['boolean', 'numeric', 'categorical', 'sentiment'])
            .describe(
                '\* `boolean` - Boolean (Pass\/Fail)\n\* `numeric` - Numeric\n\* `categorical` - Categorical\n\* `sentiment` - Sentiment'
            )
            .default(evaluationsTestOnSampleCreateBodyOutputTypeDefault)
            .describe(
                'Expected output: boolean, numeric, or categorical.\n\n\* `boolean` - Boolean (Pass\/Fail)\n\* `numeric` - Numeric\n\* `categorical` - Categorical\n\* `sentiment` - Sentiment'
            ),
        output_config: zod
            .object({
                allows_na: zod
                    .boolean()
                    .optional()
                    .describe('Whether the evaluation can return N\/A for non-applicable generations.'),
                true_is_failure: zod
                    .boolean()
                    .optional()
                    .describe(
                        'Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass\/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail.'
                    ),
                decision_threshold: zod
                    .number()
                    .min(evaluationsTestOnSampleCreateBodyOutputConfigDecisionThresholdMin)
                    .max(evaluationsTestOnSampleCreateBodyOutputConfigDecisionThresholdMax)
                    .nullish()
                    .describe(
                        'Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.'
                    ),
                min: zod
                    .number()
                    .nullish()
                    .describe(
                        'Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.'
                    ),
                max: zod
                    .number()
                    .nullish()
                    .describe(
                        'Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.'
                    ),
                step: zod
                    .number()
                    .gt(evaluationsTestOnSampleCreateBodyOutputConfigStepExclusiveMin)
                    .nullish()
                    .describe('Optional positive input increment. Does not round evaluation results.'),
                options: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .min(1)
                                .max(evaluationsTestOnSampleCreateBodyOutputConfigOptionsItemKeyMax)
                                .regex(evaluationsTestOnSampleCreateBodyOutputConfigOptionsItemKeyRegExp)
                                .describe('Stable category key.'),
                            label: zod
                                .string()
                                .min(1)
                                .max(evaluationsTestOnSampleCreateBodyOutputConfigOptionsItemLabelMax)
                                .describe('Category display label.'),
                        })
                    )
                    .min(1)
                    .max(evaluationsTestOnSampleCreateBodyOutputConfigOptionsMax)
                    .optional()
                    .describe(
                        'Categorical output options. Keys identify stored results; labels are displayed to users.'
                    ),
                selection_mode: zod
                    .enum(['single', 'multiple'])
                    .optional()
                    .describe(
                        'Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.'
                    ),
                passing_rule: zod
                    .union([
                        zod.object({
                            operator: zod
                                .enum(['gte', 'lte'])
                                .describe('Pass at or above (gte), or at or below (lte), the threshold.'),
                            threshold: zod
                                .number()
                                .describe('Finite passing threshold within any configured score bounds.'),
                        }),
                        zod.object({
                            categories: zod
                                .array(zod.string())
                                .describe(
                                    'Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.'
                    ),
            })
            .optional()
            .describe('Output settings, as on an evaluation: bounds, categories, allows_na, and passing rules.'),
        sample_ids: zod
            .array(zod.string().max(evaluationsTestOnSampleCreateBodySampleIdsItemMax))
            .max(evaluationsTestOnSampleCreateBodySampleIdsMax)
            .optional()
            .describe(
                'Test exactly these units instead of sampling, up to 3: generation event UUIDs, trace IDs, or session IDs, matching `target`. Conditions are ignored for pinned units, and unknown IDs are skipped.'
            ),
    })
    .describe("What a preview samples from: the unsaved evaluation's conditions and target.")

/**
 * Team-level clustering configuration (event filters for automated pipelines).
 */
export const LlmAnalyticsClusteringConfigListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Team-level clustering configuration (event filters for automated pipelines).
 */
export const LlmAnalyticsClusteringConfigSetEnabledCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsClusteringConfigSetEnabledCreateBody = () => zod.object({
    enabled: zod.boolean().describe('Enable or disable automated clustering for this project.'),
})

/**
 * Team-level clustering configuration (event filters for automated pipelines).
 */
export const LlmAnalyticsClusteringConfigSetEventFiltersCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsClusteringConfigSetEventFiltersCreateBody = () => zod.object({
    event_filters: zod
        .array(zod.record(zod.string(), zod.unknown()))
        .describe(
            'PostHog property filters to save for automated clustering jobs. Pass an empty array to clear filters.'
        ),
})

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const LlmAnalyticsClusteringJobsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsClusteringJobsListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const LlmAnalyticsClusteringJobsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsClusteringJobsCreateBodyNameMax = 100

export const LlmAnalyticsClusteringJobsCreateBody = () => zod.object({
    name: zod.string().max(llmAnalyticsClusteringJobsCreateBodyNameMax),
    analysis_level: zod.enum(['trace', 'generation']).describe('\* `trace` - trace\n\* `generation` - generation'),
    event_filters: zod
        .array(zod.record(zod.string(), zod.unknown()))
        .optional()
        .describe('PostHog property filters that scope this clustering job. Empty array means no filters.'),
    enabled: zod.boolean().optional(),
})

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const LlmAnalyticsClusteringJobsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this clustering job.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const LlmAnalyticsClusteringJobsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this clustering job.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsClusteringJobsPartialUpdateBodyNameMax = 100

export const LlmAnalyticsClusteringJobsPartialUpdateBody = () => zod.object({
    name: zod.string().max(llmAnalyticsClusteringJobsPartialUpdateBodyNameMax).optional(),
    analysis_level: zod
        .enum(['trace', 'generation'])
        .optional()
        .describe('\* `trace` - trace\n\* `generation` - generation'),
    event_filters: zod
        .array(zod.record(zod.string(), zod.unknown()))
        .optional()
        .describe('PostHog property filters that scope this clustering job. Empty array means no filters.'),
    enabled: zod.boolean().optional(),
})

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const LlmAnalyticsClusteringJobsDestroyParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this clustering job.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Get the evaluation config for this team
 */
export const LlmAnalyticsEvaluationConfigRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Set the active provider key for evaluations
 */
export const LlmAnalyticsEvaluationConfigSetActiveKeyCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsEvaluationConfigSetActiveKeyCreateBody = () => zod.object({
    key_id: zod
        .string()
        .describe(
            "UUID of an existing LLM provider key (state must be 'ok') to mark as the active key for running llm_judge evaluations team-wide."
        ),
})

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const LlmAnalyticsEvaluationReportsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsEvaluationReportsListQueryParams = () => zod.object({
    evaluation: zod.string().optional().describe('Only return report configs for this evaluation UUID.'),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const LlmAnalyticsEvaluationReportsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsEvaluationReportsCreateBodyMaxSampleSizeMin = -2147483648
export const llmAnalyticsEvaluationReportsCreateBodyMaxSampleSizeMax = 2147483647

export const llmAnalyticsEvaluationReportsCreateBodyTriggerThresholdMin = 100
export const llmAnalyticsEvaluationReportsCreateBodyTriggerThresholdMax = 10000

export const llmAnalyticsEvaluationReportsCreateBodyCooldownMinutesMin = 60
export const llmAnalyticsEvaluationReportsCreateBodyCooldownMinutesMax = 1440

export const llmAnalyticsEvaluationReportsCreateBodyDailyRunCapMax = 24

export const LlmAnalyticsEvaluationReportsCreateBody = () => zod.object({
    evaluation: zod.string().describe('UUID of the evaluation this report config belongs to.'),
    frequency: zod
        .enum(['scheduled', 'every_n'])
        .describe('\* `scheduled` - Scheduled\n\* `every_n` - Every N')
        .optional()
        .describe(
            "How report generation is triggered. 'every_n' fires once N new evaluation results have accumulated (subject to cooldown_minutes and daily_run_cap). 'scheduled' fires on the cadence defined by rrule.\n\n\* `scheduled` - Scheduled\n\* `every_n` - Every N"
        ),
    rrule: zod
        .string()
        .optional()
        .describe(
            "RFC 5545 recurrence rule string for scheduled reports. Only daily and weekly cadences are supported: use 'FREQ=DAILY' or 'FREQ=WEEKLY;BYDAY=MO,FR'. Required when frequency is 'scheduled'; ignored otherwise."
        ),
    delivery_targets: zod
        .unknown()
        .optional()
        .describe(
            "List of delivery targets. Each entry is either {type: 'email', value: 'user@example.com'} or {type: 'slack', integration_id: <int>, channel: '<channel>'}. Slack integration_id must belong to this team."
        ),
    max_sample_size: zod
        .number()
        .min(llmAnalyticsEvaluationReportsCreateBodyMaxSampleSizeMin)
        .max(llmAnalyticsEvaluationReportsCreateBodyMaxSampleSizeMax)
        .optional()
        .describe('Maximum number of evaluation runs included in each report. Defaults to 200.'),
    enabled: zod.boolean().optional().describe('Whether report delivery is active. Disabled configs do not fire.'),
    report_prompt_guidance: zod
        .string()
        .optional()
        .describe(
            'Optional custom instructions appended to the AI report prompt to steer focus, scope, or section choices without modifying the base prompt.'
        ),
    trigger_threshold: zod
        .number()
        .min(llmAnalyticsEvaluationReportsCreateBodyTriggerThresholdMin)
        .max(llmAnalyticsEvaluationReportsCreateBodyTriggerThresholdMax)
        .nullish()
        .describe(
            "Number of new evaluation results that triggers a report (every_n mode only). Min 100, max 10000. Defaults to 100. Required when frequency is 'every_n'."
        ),
    cooldown_minutes: zod
        .number()
        .min(llmAnalyticsEvaluationReportsCreateBodyCooldownMinutesMin)
        .max(llmAnalyticsEvaluationReportsCreateBodyCooldownMinutesMax)
        .optional()
        .describe(
            'Minimum minutes between count-triggered reports to prevent spam (every_n mode only). Min 60, max 1440 (24 hours). Defaults to 1440.'
        ),
    daily_run_cap: zod
        .number()
        .min(1)
        .max(llmAnalyticsEvaluationReportsCreateBodyDailyRunCapMax)
        .optional()
        .describe(
            'Maximum count-triggered report runs per calendar day (UTC). Min 1, max 24 (one per cooldown window). Defaults to 10.'
        ),
})

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const LlmAnalyticsEvaluationReportsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation report.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const LlmAnalyticsEvaluationReportsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation report.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsEvaluationReportsPartialUpdateBodyMaxSampleSizeMin = -2147483648
export const llmAnalyticsEvaluationReportsPartialUpdateBodyMaxSampleSizeMax = 2147483647

export const llmAnalyticsEvaluationReportsPartialUpdateBodyTriggerThresholdMin = 100
export const llmAnalyticsEvaluationReportsPartialUpdateBodyTriggerThresholdMax = 10000

export const llmAnalyticsEvaluationReportsPartialUpdateBodyCooldownMinutesMin = 60
export const llmAnalyticsEvaluationReportsPartialUpdateBodyCooldownMinutesMax = 1440

export const llmAnalyticsEvaluationReportsPartialUpdateBodyDailyRunCapMax = 24

export const LlmAnalyticsEvaluationReportsPartialUpdateBody = () => zod.object({
    frequency: zod
        .enum(['scheduled', 'every_n'])
        .describe('\* `scheduled` - Scheduled\n\* `every_n` - Every N')
        .optional()
        .describe(
            "How report generation is triggered. 'every_n' fires once N new evaluation results have accumulated (subject to cooldown_minutes and daily_run_cap). 'scheduled' fires on the cadence defined by rrule.\n\n\* `scheduled` - Scheduled\n\* `every_n` - Every N"
        ),
    rrule: zod
        .string()
        .optional()
        .describe(
            "RFC 5545 recurrence rule string for scheduled reports. Only daily and weekly cadences are supported: use 'FREQ=DAILY' or 'FREQ=WEEKLY;BYDAY=MO,FR'. Required when frequency is 'scheduled'; ignored otherwise."
        ),
    delivery_targets: zod
        .unknown()
        .optional()
        .describe(
            "List of delivery targets. Each entry is either {type: 'email', value: 'user@example.com'} or {type: 'slack', integration_id: <int>, channel: '<channel>'}. Slack integration_id must belong to this team."
        ),
    max_sample_size: zod
        .number()
        .min(llmAnalyticsEvaluationReportsPartialUpdateBodyMaxSampleSizeMin)
        .max(llmAnalyticsEvaluationReportsPartialUpdateBodyMaxSampleSizeMax)
        .optional()
        .describe('Maximum number of evaluation runs included in each report. Defaults to 200.'),
    enabled: zod.boolean().optional().describe('Whether report delivery is active. Disabled configs do not fire.'),
    report_prompt_guidance: zod
        .string()
        .optional()
        .describe(
            'Optional custom instructions appended to the AI report prompt to steer focus, scope, or section choices without modifying the base prompt.'
        ),
    trigger_threshold: zod
        .number()
        .min(llmAnalyticsEvaluationReportsPartialUpdateBodyTriggerThresholdMin)
        .max(llmAnalyticsEvaluationReportsPartialUpdateBodyTriggerThresholdMax)
        .nullish()
        .describe(
            "Number of new evaluation results that triggers a report (every_n mode only). Min 100, max 10000. Defaults to 100. Required when frequency is 'every_n'."
        ),
    cooldown_minutes: zod
        .number()
        .min(llmAnalyticsEvaluationReportsPartialUpdateBodyCooldownMinutesMin)
        .max(llmAnalyticsEvaluationReportsPartialUpdateBodyCooldownMinutesMax)
        .optional()
        .describe(
            'Minimum minutes between count-triggered reports to prevent spam (every_n mode only). Min 60, max 1440 (24 hours). Defaults to 1440.'
        ),
    daily_run_cap: zod
        .number()
        .min(1)
        .max(llmAnalyticsEvaluationReportsPartialUpdateBodyDailyRunCapMax)
        .optional()
        .describe(
            'Maximum count-triggered report runs per calendar day (UTC). Min 1, max 24 (one per cooldown window). Defaults to 10.'
        ),
})

/**
 * Trigger immediate report generation.
 */
export const LlmAnalyticsEvaluationReportsGenerateCreateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation report.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * List report runs (history) for this report.
 */
export const LlmAnalyticsEvaluationReportsRunsListParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this evaluation report.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsEvaluationReportsRunsListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

/**
 * List available models, for one provider or for every supported provider.
 */
export const LlmAnalyticsModelsRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsModelsRetrieveQueryParams = () => zod.object({
    key_id: zod
        .string()
        .optional()
        .describe(
            'Optional provider key UUID. When supplied, models reachable with that specific key are returned (useful for Azure OpenAI, where the deployment list depends on the configured endpoint). A key belongs to exactly one provider, so `provider` may be omitted alongside it; when both are given they must agree.'
        ),
    provider: zod
        .enum([
            'anthropic',
            'azure_openai',
            'fireworks',
            'gemini',
            'minimax',
            'openai',
            'openai_compatible',
            'openrouter',
            'system_one',
            'together_ai',
        ])
        .optional()
        .describe(
            'LLM provider to list models for. Omit it to list every supported provider and its models in one call.'
        ),
})

export const LlmAnalyticsProviderKeysListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsProviderKeysListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

export const LlmAnalyticsProviderKeysRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this llm provider key.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsReviewQueueItemsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsReviewQueueItemsListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    order_by: zod.string().optional().describe('Order by `created_at` or `updated_at`.'),
    queue_id: zod.string().optional().describe('Filter by a specific review queue ID.'),
    search: zod.string().optional().describe('Search pending trace IDs.'),
    trace_id: zod.string().optional().describe('Filter by an exact trace ID.'),
    trace_id__in: zod.string().optional().describe('Filter by multiple trace IDs separated by commas.'),
})

export const LlmAnalyticsReviewQueueItemsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsReviewQueueItemsCreateBodyTraceIdMax = 255

export const LlmAnalyticsReviewQueueItemsCreateBody = () => zod.object({
    queue_id: zod.string().describe('Review queue ID that should own this pending trace.'),
    trace_id: zod
        .string()
        .max(llmAnalyticsReviewQueueItemsCreateBodyTraceIdMax)
        .describe('Trace ID to add to the selected review queue.'),
})

export const LlmAnalyticsReviewQueueItemsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this review queue item.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsReviewQueueItemsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this review queue item.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsReviewQueueItemsPartialUpdateBody = () => zod.object({
    queue_id: zod.string().optional().describe('Review queue ID that should own this pending trace.'),
})

export const LlmAnalyticsReviewQueueItemsDestroyParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this review queue item.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsReviewQueuesListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsReviewQueuesListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    name: zod.string().optional(),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    order_by: zod.string().optional().describe('Order by `name`, `updated_at`, or `created_at`.'),
    search: zod.string().optional().describe('Search review queue names.'),
})

export const LlmAnalyticsReviewQueuesCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsReviewQueuesCreateBodyNameMax = 255

export const LlmAnalyticsReviewQueuesCreateBody = () => zod.object({
    name: zod.string().max(llmAnalyticsReviewQueuesCreateBodyNameMax).describe('Human-readable queue name.'),
})

export const LlmAnalyticsReviewQueuesRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this review queue.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsReviewQueuesPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this review queue.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsReviewQueuesPartialUpdateBodyNameMax = 255

export const LlmAnalyticsReviewQueuesPartialUpdateBody = () => zod.object({
    name: zod
        .string()
        .max(llmAnalyticsReviewQueuesPartialUpdateBodyNameMax)
        .optional()
        .describe('Human-readable queue name.'),
})

export const LlmAnalyticsReviewQueuesDestroyParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this review queue.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsScoreDefinitionsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsScoreDefinitionsListQueryTagMatchDefault = `any`

export const LlmAnalyticsScoreDefinitionsListQueryParams = () => zod.object({
    archived: zod.boolean().optional().describe('Filter by archived state.'),
    calculation: zod
        .enum(['composite', 'reported'])
        .optional()
        .describe('Filter reported or composite scorers.\n\n\* `reported` - Reported\n\* `composite` - Composite'),
    created_by: zod.number().optional().describe("Filter by the creator's user ID."),
    input_definition_id: zod
        .string()
        .optional()
        .describe('Find current composite scorers that depend on this input scorer.'),
    kind: zod.string().optional().describe('Filter by scorer kind.'),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    order_by: zod.string().optional().describe('Sort by name, kind, created_at, updated_at, or current_version.'),
    scope: zod.enum(['experiment', 'item']).optional().describe('\* `item` - Item\n\* `experiment` - Experiment'),
    search: zod.string().optional().describe('Search scorers by name, short name, or description.'),
    tag_match: zod
        .enum(['any', 'all'])
        .default(llmAnalyticsScoreDefinitionsListQueryTagMatchDefault)
        .describe(
            'Match any selected tag (OR) or all selected tags (AND). Additional tags are allowed.\n\n\* `any` - Any\n\* `all` - All'
        ),
    tags: zod
        .string()
        .optional()
        .describe(
            'JSON array of tag names, for example [\"quality\",\"production\"]. Up to 20 tags. An empty array disables tag filtering.'
        ),
})

export const LlmAnalyticsScoreDefinitionsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsScoreDefinitionsCreateBodyTagsItemMax = 255

export const llmAnalyticsScoreDefinitionsCreateBodyTagsMax = 100

export const llmAnalyticsScoreDefinitionsCreateBodyApplyToSuiteKeysItemMax = 255

export const llmAnalyticsScoreDefinitionsCreateBodyApplyToSuiteKeysMax = 100

export const llmAnalyticsScoreDefinitionsCreateBodyScopeDefault = `item`
export const llmAnalyticsScoreDefinitionsCreateBodyCalculationDefault = `reported`
export const llmAnalyticsScoreDefinitionsCreateBodyCompositionOneExpressionMax = 1024

export const llmAnalyticsScoreDefinitionsCreateBodyCompositionOneInputsItemAliasMax = 32

export const llmAnalyticsScoreDefinitionsCreateBodyCompositionOneInputsItemAliasRegExp = new RegExp(
    '^[a-z][a-z0-9_]{0,31}$'
)
export const llmAnalyticsScoreDefinitionsCreateBodyCompositionOneInputsItemCategoryMax = 128

export const llmAnalyticsScoreDefinitionsCreateBodyNameMax = 255

export const llmAnalyticsScoreDefinitionsCreateBodyShortNameMax = 40

export const llmAnalyticsScoreDefinitionsCreateBodyArchivedDefault = false
export const llmAnalyticsScoreDefinitionsCreateBodyConfigOneOneOptionsItemKeyMax = 128

export const llmAnalyticsScoreDefinitionsCreateBodyConfigOneOneOptionsItemLabelMax = 256

export const llmAnalyticsScoreDefinitionsCreateBodyConfigOneOnePassingRuleOneCategoriesItemMax = 128

export const LlmAnalyticsScoreDefinitionsCreateBody = () => zod.object({
    tags: zod
        .array(zod.string().max(llmAnalyticsScoreDefinitionsCreateBodyTagsItemMax))
        .max(llmAnalyticsScoreDefinitionsCreateBodyTagsMax)
        .optional()
        .describe('Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.'),
    apply_to_suite_keys: zod
        .array(zod.string().max(llmAnalyticsScoreDefinitionsCreateBodyApplyToSuiteKeysItemMax))
        .max(llmAnalyticsScoreDefinitionsCreateBodyApplyToSuiteKeysMax)
        .optional()
        .describe('Apply this version to these suites for future runs. Omit to preserve existing assignments.'),
    scope: zod
        .enum(['item', 'experiment'])
        .describe('\* `item` - Item\n\* `experiment` - Experiment')
        .default(llmAnalyticsScoreDefinitionsCreateBodyScopeDefault),
    calculation: zod
        .enum(['reported', 'composite'])
        .describe('\* `reported` - Reported\n\* `composite` - Composite')
        .default(llmAnalyticsScoreDefinitionsCreateBodyCalculationDefault)
        .describe(
            'Reported or composite. This cannot be changed after creation.\n\n\* `reported` - Reported\n\* `composite` - Composite'
        ),
    composition: zod
        .union([
            zod.object({
                expression: zod
                    .string()
                    .max(llmAnalyticsScoreDefinitionsCreateBodyCompositionOneExpressionMax)
                    .describe(
                        'Formula using the declared input aliases. Supports +, -, \*, \/, comparisons, and\/or\/not, conditional expressions, and number(), min(), max(), abs(). Boolean inputs are raw values: number(True) is 1 and number(False) is 0, regardless of passing rules. Categorical inputs are lists of keys: use \"good\" in relevance. Examples: (2 \* precision + recall) \/ 3; safe and correct; \"good\" if correct else \"bad\". Every input alias must appear. Line breaks are allowed. Arithmetic results use 12 significant digits. Up to 1,024 characters and 16 input scorers.'
                    ),
                inputs: zod
                    .array(
                        zod.object({
                            alias: zod
                                .string()
                                .max(llmAnalyticsScoreDefinitionsCreateBodyCompositionOneInputsItemAliasMax)
                                .regex(llmAnalyticsScoreDefinitionsCreateBodyCompositionOneInputsItemAliasRegExp)
                                .describe(
                                    'Input name used in the formula. Start with a lowercase letter; use letters, digits, and underscores.'
                                ),
                            scorer_version_id: zod
                                .string()
                                .describe(
                                    "Version of the input item scorer. Experiment formulas use its definition to find the run's results unless the version policy is exact."
                                ),
                            statistic: zod
                                .enum(['pass_rate', 'mean', 'true_rate', 'category_rate'])
                                .optional()
                                .describe(
                                    '\* `pass_rate` - pass_rate\n\* `mean` - mean\n\* `true_rate` - true_rate\n\* `category_rate` - category_rate'
                                ),
                            version_policy: zod
                                .enum(['run', 'exact', 'combine'])
                                .optional()
                                .describe('\* `run` - run\n\* `exact` - exact\n\* `combine` - combine'),
                            category: zod
                                .string()
                                .max(llmAnalyticsScoreDefinitionsCreateBodyCompositionOneInputsItemCategoryMax)
                                .optional(),
                        })
                    )
                    .describe(
                        'Named inputs. Item formulas use reported results from exact versions. Experiment formulas use statistics from item scorers.'
                    ),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Required for composite scorers: expression and exact input versions.'),
    name: zod.string().max(llmAnalyticsScoreDefinitionsCreateBodyNameMax).describe('Human-readable scorer name.'),
    short_name: zod
        .string()
        .max(llmAnalyticsScoreDefinitionsCreateBodyShortNameMax)
        .optional()
        .describe('Optional compact label. Blank uses the full name.'),
    description: zod.string().nullish().describe('Optional human-readable description.'),
    kind: zod
        .enum(['categorical', 'numeric', 'boolean'])
        .describe('\* `categorical` - categorical\n\* `numeric` - numeric\n\* `boolean` - boolean')
        .describe(
            'Scorer kind. This cannot be changed after creation.\n\n\* `categorical` - categorical\n\* `numeric` - numeric\n\* `boolean` - boolean'
        ),
    archived: zod
        .boolean()
        .default(llmAnalyticsScoreDefinitionsCreateBodyArchivedDefault)
        .describe('New scorers are always created as active.'),
    config: zod
        .union([
            zod.object({
                options: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .max(llmAnalyticsScoreDefinitionsCreateBodyConfigOneOneOptionsItemKeyMax)
                                .describe(
                                    'Stable option key. Use lowercase letters, numbers, underscores, or hyphens.'
                                ),
                            label: zod
                                .string()
                                .max(llmAnalyticsScoreDefinitionsCreateBodyConfigOneOneOptionsItemLabelMax)
                                .describe('Human-readable option label.'),
                        })
                    )
                    .describe('Ordered categorical options available to the scorer.'),
                selection_mode: zod
                    .enum(['single', 'multiple'])
                    .describe('\* `single` - single\n\* `multiple` - multiple')
                    .optional()
                    .describe(
                        'Whether reviewers can select one option or multiple options. Defaults to `single`.\n\n\* `single` - single\n\* `multiple` - multiple'
                    ),
                min_selections: zod
                    .number()
                    .min(1)
                    .nullish()
                    .describe(
                        'Optional minimum number of options that can be selected when `selection_mode` is `multiple`.'
                    ),
                max_selections: zod
                    .number()
                    .min(1)
                    .nullish()
                    .describe(
                        'Optional maximum number of options that can be selected when `selection_mode` is `multiple`.'
                    ),
                passing_rule: zod
                    .union([
                        zod.object({
                            categories: zod
                                .array(
                                    zod
                                        .string()
                                        .max(
                                            llmAnalyticsScoreDefinitionsCreateBodyConfigOneOnePassingRuleOneCategoriesItemMax
                                        )
                                )
                                .describe(
                                    'Passing category keys. Every returned category must be included. An empty list makes all accepted offline results fail.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional passing categories. Omit or set null for neutral scores. Each scorer version keeps its own rule.'
                    ),
            }),
            zod.object({
                min: zod.number().nullish().describe('Optional inclusive minimum score.'),
                max: zod.number().nullish().describe('Optional inclusive maximum score.'),
                step: zod
                    .number()
                    .nullish()
                    .describe('Optional increment step for numeric input, for example 1 or 0.5.'),
                passing_rule: zod
                    .union([
                        zod.object({
                            operator: zod
                                .enum(['gte', 'lte'])
                                .describe('\* `gte` - At or above\n\* `lte` - At or below')
                                .describe(
                                    'Pass at or above (gte), or at or below (lte), the threshold.\n\n\* `gte` - At or above\n\* `lte` - At or below'
                                ),
                            threshold: zod
                                .number()
                                .describe('Finite passing threshold within any configured score bounds.'),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional passing rule. Omit or set null for neutral scores. Each scorer version keeps its own rule.'
                    ),
            }),
            zod.object({
                true_is_failure: zod
                    .boolean()
                    .nullish()
                    .describe(
                        'Whether true means failure. False, omitted, or null means true passes in offline evaluations.'
                    ),
                true_label: zod.string().optional().describe('Optional label for a true value.'),
                false_label: zod.string().optional().describe('Optional label for a false value.'),
            }),
        ])
        .describe('Initial immutable scorer configuration.'),
})

export const LlmAnalyticsScoreDefinitionsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this score definition.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsScoreDefinitionsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this score definition.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsScoreDefinitionsPartialUpdateBodyTagsItemMax = 255

export const llmAnalyticsScoreDefinitionsPartialUpdateBodyTagsMax = 100

export const llmAnalyticsScoreDefinitionsPartialUpdateBodyApplyToSuiteKeysItemMax = 255

export const llmAnalyticsScoreDefinitionsPartialUpdateBodyApplyToSuiteKeysMax = 100

export const llmAnalyticsScoreDefinitionsPartialUpdateBodyNameMax = 255

export const llmAnalyticsScoreDefinitionsPartialUpdateBodyShortNameMax = 40

export const LlmAnalyticsScoreDefinitionsPartialUpdateBody = () => zod.object({
    tags: zod
        .array(zod.string().max(llmAnalyticsScoreDefinitionsPartialUpdateBodyTagsItemMax))
        .max(llmAnalyticsScoreDefinitionsPartialUpdateBodyTagsMax)
        .optional()
        .describe('Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.'),
    apply_to_suite_keys: zod
        .array(zod.string().max(llmAnalyticsScoreDefinitionsPartialUpdateBodyApplyToSuiteKeysItemMax))
        .max(llmAnalyticsScoreDefinitionsPartialUpdateBodyApplyToSuiteKeysMax)
        .optional()
        .describe('Apply this version to these suites for future runs. Omit to preserve existing assignments.'),
    suite_version_id: zod
        .string()
        .optional()
        .describe('Exact version to assign to the selected suites. Defaults to the current version.'),
    name: zod
        .string()
        .max(llmAnalyticsScoreDefinitionsPartialUpdateBodyNameMax)
        .optional()
        .describe('Updated scorer name.'),
    short_name: zod
        .string()
        .max(llmAnalyticsScoreDefinitionsPartialUpdateBodyShortNameMax)
        .optional()
        .describe('Updated compact label. Blank uses the full name.'),
    description: zod.string().nullish().describe('Updated scorer description.'),
    archived: zod.boolean().optional().describe('Whether the scorer is archived.'),
})

export const LlmAnalyticsScoreDefinitionsNewVersionCreateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this score definition.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyApplyToSuiteKeysItemMax = 255

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyApplyToSuiteKeysMax = 100

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyCompositionOneExpressionMax = 1024

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyCompositionOneInputsItemAliasMax = 32

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyCompositionOneInputsItemAliasRegExp = new RegExp(
    '^[a-z][a-z0-9_]{0,31}$'
)
export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyCompositionOneInputsItemCategoryMax = 128

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyShortNameMax = 40

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyNameMax = 255

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyConfigOneOneOptionsItemKeyMax = 128

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyConfigOneOneOptionsItemLabelMax = 256

export const llmAnalyticsScoreDefinitionsNewVersionCreateBodyConfigOneOnePassingRuleOneCategoriesItemMax = 128

export const LlmAnalyticsScoreDefinitionsNewVersionCreateBody = () => zod.object({
    apply_to_suite_keys: zod
        .array(zod.string().max(llmAnalyticsScoreDefinitionsNewVersionCreateBodyApplyToSuiteKeysItemMax))
        .max(llmAnalyticsScoreDefinitionsNewVersionCreateBodyApplyToSuiteKeysMax)
        .optional()
        .describe('Apply this version to these suites for future runs. Omit to preserve existing assignments.'),
    composition: zod
        .union([
            zod.object({
                expression: zod
                    .string()
                    .max(llmAnalyticsScoreDefinitionsNewVersionCreateBodyCompositionOneExpressionMax)
                    .describe(
                        'Formula using the declared input aliases. Supports +, -, \*, \/, comparisons, and\/or\/not, conditional expressions, and number(), min(), max(), abs(). Boolean inputs are raw values: number(True) is 1 and number(False) is 0, regardless of passing rules. Categorical inputs are lists of keys: use \"good\" in relevance. Examples: (2 \* precision + recall) \/ 3; safe and correct; \"good\" if correct else \"bad\". Every input alias must appear. Line breaks are allowed. Arithmetic results use 12 significant digits. Up to 1,024 characters and 16 input scorers.'
                    ),
                inputs: zod
                    .array(
                        zod.object({
                            alias: zod
                                .string()
                                .max(llmAnalyticsScoreDefinitionsNewVersionCreateBodyCompositionOneInputsItemAliasMax)
                                .regex(
                                    llmAnalyticsScoreDefinitionsNewVersionCreateBodyCompositionOneInputsItemAliasRegExp
                                )
                                .describe(
                                    'Input name used in the formula. Start with a lowercase letter; use letters, digits, and underscores.'
                                ),
                            scorer_version_id: zod
                                .string()
                                .describe(
                                    "Version of the input item scorer. Experiment formulas use its definition to find the run's results unless the version policy is exact."
                                ),
                            statistic: zod
                                .enum(['pass_rate', 'mean', 'true_rate', 'category_rate'])
                                .optional()
                                .describe(
                                    '\* `pass_rate` - pass_rate\n\* `mean` - mean\n\* `true_rate` - true_rate\n\* `category_rate` - category_rate'
                                ),
                            version_policy: zod
                                .enum(['run', 'exact', 'combine'])
                                .optional()
                                .describe('\* `run` - run\n\* `exact` - exact\n\* `combine` - combine'),
                            category: zod
                                .string()
                                .max(
                                    llmAnalyticsScoreDefinitionsNewVersionCreateBodyCompositionOneInputsItemCategoryMax
                                )
                                .optional(),
                        })
                    )
                    .describe(
                        'Named inputs. Item formulas use reported results from exact versions. Experiment formulas use statistics from item scorers.'
                    ),
            }),
            zod.null(),
        ])
        .optional()
        .describe('Required for a composite scorer. Creates a new immutable formula and input selection.'),
    short_name: zod
        .string()
        .max(llmAnalyticsScoreDefinitionsNewVersionCreateBodyShortNameMax)
        .optional()
        .describe('Updated compact label, saved with this version.'),
    name: zod
        .string()
        .max(llmAnalyticsScoreDefinitionsNewVersionCreateBodyNameMax)
        .optional()
        .describe('Updated scorer name, saved with this version.'),
    description: zod.string().nullish().describe('Updated scorer description, saved with this version.'),
    config: zod
        .union([
            zod.object({
                options: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .max(llmAnalyticsScoreDefinitionsNewVersionCreateBodyConfigOneOneOptionsItemKeyMax)
                                .describe(
                                    'Stable option key. Use lowercase letters, numbers, underscores, or hyphens.'
                                ),
                            label: zod
                                .string()
                                .max(llmAnalyticsScoreDefinitionsNewVersionCreateBodyConfigOneOneOptionsItemLabelMax)
                                .describe('Human-readable option label.'),
                        })
                    )
                    .describe('Ordered categorical options available to the scorer.'),
                selection_mode: zod
                    .enum(['single', 'multiple'])
                    .describe('\* `single` - single\n\* `multiple` - multiple')
                    .optional()
                    .describe(
                        'Whether reviewers can select one option or multiple options. Defaults to `single`.\n\n\* `single` - single\n\* `multiple` - multiple'
                    ),
                min_selections: zod
                    .number()
                    .min(1)
                    .nullish()
                    .describe(
                        'Optional minimum number of options that can be selected when `selection_mode` is `multiple`.'
                    ),
                max_selections: zod
                    .number()
                    .min(1)
                    .nullish()
                    .describe(
                        'Optional maximum number of options that can be selected when `selection_mode` is `multiple`.'
                    ),
                passing_rule: zod
                    .union([
                        zod.object({
                            categories: zod
                                .array(
                                    zod
                                        .string()
                                        .max(
                                            llmAnalyticsScoreDefinitionsNewVersionCreateBodyConfigOneOnePassingRuleOneCategoriesItemMax
                                        )
                                )
                                .describe(
                                    'Passing category keys. Every returned category must be included. An empty list makes all accepted offline results fail.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional passing categories. Omit or set null for neutral scores. Each scorer version keeps its own rule.'
                    ),
            }),
            zod.object({
                min: zod.number().nullish().describe('Optional inclusive minimum score.'),
                max: zod.number().nullish().describe('Optional inclusive maximum score.'),
                step: zod
                    .number()
                    .nullish()
                    .describe('Optional increment step for numeric input, for example 1 or 0.5.'),
                passing_rule: zod
                    .union([
                        zod.object({
                            operator: zod
                                .enum(['gte', 'lte'])
                                .describe('\* `gte` - At or above\n\* `lte` - At or below')
                                .describe(
                                    'Pass at or above (gte), or at or below (lte), the threshold.\n\n\* `gte` - At or above\n\* `lte` - At or below'
                                ),
                            threshold: zod
                                .number()
                                .describe('Finite passing threshold within any configured score bounds.'),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional passing rule. Omit or set null for neutral scores. Each scorer version keeps its own rule.'
                    ),
            }),
            zod.object({
                true_is_failure: zod
                    .boolean()
                    .nullish()
                    .describe(
                        'Whether true means failure. False, omitted, or null means true passes in offline evaluations.'
                    ),
                true_label: zod.string().optional().describe('Optional label for a true value.'),
                false_label: zod.string().optional().describe('Optional label for a false value.'),
            }),
        ])
        .describe('Next immutable scorer configuration.'),
    base_version: zod
        .number()
        .min(1)
        .optional()
        .describe(
            "Version number the caller observed before requesting this bump. If provided and it does not match the scorer's current version, the request fails with 409. Omit to skip the optimistic-concurrency check."
        ),
})

export const LlmAnalyticsScoreDefinitionsVersionsListParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this score definition.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsScoreDefinitionsVersionsListQueryCursorMax = 2048

export const llmAnalyticsScoreDefinitionsVersionsListQueryLimitDefault = 50
export const llmAnalyticsScoreDefinitionsVersionsListQueryLimitMax = 100

export const LlmAnalyticsScoreDefinitionsVersionsListQueryParams = () => zod.object({
    cursor: zod
        .string()
        .min(1)
        .max(llmAnalyticsScoreDefinitionsVersionsListQueryCursorMax)
        .optional()
        .describe('Continuation cursor from the prior page.'),
    limit: zod
        .number()
        .min(1)
        .max(llmAnalyticsScoreDefinitionsVersionsListQueryLimitMax)
        .default(llmAnalyticsScoreDefinitionsVersionsListQueryLimitDefault)
        .describe('Maximum versions to return.'),
})

export const LlmAnalyticsScoreDefinitionsVersionsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this score definition.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    version_id: zod.string().describe('Immutable version UUID.'),
})

export const LlmAnalyticsScoreDefinitionsValidateCompositionCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyScopeDefault = `item`
export const llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyCompositionOneExpressionMax = 1024

export const llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyCompositionOneInputsItemAliasMax = 32

export const llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyCompositionOneInputsItemAliasRegExp = new RegExp(
    '^[a-z][a-z0-9_]{0,31}$'
)
export const llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyCompositionOneInputsItemCategoryMax = 128

export const llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyConfigOneOneOptionsItemKeyMax = 128

export const llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyConfigOneOneOptionsItemLabelMax = 256

export const llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyConfigOneOnePassingRuleOneCategoriesItemMax = 128

export const LlmAnalyticsScoreDefinitionsValidateCompositionCreateBody = () => zod.object({
    scope: zod
        .enum(['item', 'experiment'])
        .describe('\* `item` - Item\n\* `experiment` - Experiment')
        .default(llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyScopeDefault),
    kind: zod
        .enum(['categorical', 'numeric', 'boolean'])
        .describe('\* `categorical` - categorical\n\* `numeric` - numeric\n\* `boolean` - boolean')
        .describe(
            'Expected formula output kind.\n\n\* `categorical` - categorical\n\* `numeric` - numeric\n\* `boolean` - boolean'
        ),
    composition: zod
        .object({
            expression: zod
                .string()
                .max(llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyCompositionOneExpressionMax)
                .describe(
                    'Formula using the declared input aliases. Supports +, -, \*, \/, comparisons, and\/or\/not, conditional expressions, and number(), min(), max(), abs(). Boolean inputs are raw values: number(True) is 1 and number(False) is 0, regardless of passing rules. Categorical inputs are lists of keys: use \"good\" in relevance. Examples: (2 \* precision + recall) \/ 3; safe and correct; \"good\" if correct else \"bad\". Every input alias must appear. Line breaks are allowed. Arithmetic results use 12 significant digits. Up to 1,024 characters and 16 input scorers.'
                ),
            inputs: zod
                .array(
                    zod.object({
                        alias: zod
                            .string()
                            .max(
                                llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyCompositionOneInputsItemAliasMax
                            )
                            .regex(
                                llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyCompositionOneInputsItemAliasRegExp
                            )
                            .describe(
                                'Input name used in the formula. Start with a lowercase letter; use letters, digits, and underscores.'
                            ),
                        scorer_version_id: zod
                            .string()
                            .describe(
                                "Version of the input item scorer. Experiment formulas use its definition to find the run's results unless the version policy is exact."
                            ),
                        statistic: zod
                            .enum(['pass_rate', 'mean', 'true_rate', 'category_rate'])
                            .optional()
                            .describe(
                                '\* `pass_rate` - pass_rate\n\* `mean` - mean\n\* `true_rate` - true_rate\n\* `category_rate` - category_rate'
                            ),
                        version_policy: zod
                            .enum(['run', 'exact', 'combine'])
                            .optional()
                            .describe('\* `run` - run\n\* `exact` - exact\n\* `combine` - combine'),
                        category: zod
                            .string()
                            .max(
                                llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyCompositionOneInputsItemCategoryMax
                            )
                            .optional(),
                    })
                )
                .describe(
                    'Named inputs. Item formulas use reported results from exact versions. Experiment formulas use statistics from item scorers.'
                ),
        })
        .describe('Formula and pinned input versions to validate without saving.'),
    config: zod
        .union([
            zod.object({
                options: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .max(
                                    llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyConfigOneOneOptionsItemKeyMax
                                )
                                .describe(
                                    'Stable option key. Use lowercase letters, numbers, underscores, or hyphens.'
                                ),
                            label: zod
                                .string()
                                .max(
                                    llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyConfigOneOneOptionsItemLabelMax
                                )
                                .describe('Human-readable option label.'),
                        })
                    )
                    .describe('Ordered categorical options available to the scorer.'),
                selection_mode: zod
                    .enum(['single', 'multiple'])
                    .describe('\* `single` - single\n\* `multiple` - multiple')
                    .optional()
                    .describe(
                        'Whether reviewers can select one option or multiple options. Defaults to `single`.\n\n\* `single` - single\n\* `multiple` - multiple'
                    ),
                min_selections: zod
                    .number()
                    .min(1)
                    .nullish()
                    .describe(
                        'Optional minimum number of options that can be selected when `selection_mode` is `multiple`.'
                    ),
                max_selections: zod
                    .number()
                    .min(1)
                    .nullish()
                    .describe(
                        'Optional maximum number of options that can be selected when `selection_mode` is `multiple`.'
                    ),
                passing_rule: zod
                    .union([
                        zod.object({
                            categories: zod
                                .array(
                                    zod
                                        .string()
                                        .max(
                                            llmAnalyticsScoreDefinitionsValidateCompositionCreateBodyConfigOneOnePassingRuleOneCategoriesItemMax
                                        )
                                )
                                .describe(
                                    'Passing category keys. Every returned category must be included. An empty list makes all accepted offline results fail.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional passing categories. Omit or set null for neutral scores. Each scorer version keeps its own rule.'
                    ),
            }),
            zod.object({
                min: zod.number().nullish().describe('Optional inclusive minimum score.'),
                max: zod.number().nullish().describe('Optional inclusive maximum score.'),
                step: zod
                    .number()
                    .nullish()
                    .describe('Optional increment step for numeric input, for example 1 or 0.5.'),
                passing_rule: zod
                    .union([
                        zod.object({
                            operator: zod
                                .enum(['gte', 'lte'])
                                .describe('\* `gte` - At or above\n\* `lte` - At or below')
                                .describe(
                                    'Pass at or above (gte), or at or below (lte), the threshold.\n\n\* `gte` - At or above\n\* `lte` - At or below'
                                ),
                            threshold: zod
                                .number()
                                .describe('Finite passing threshold within any configured score bounds.'),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Optional passing rule. Omit or set null for neutral scores. Each scorer version keeps its own rule.'
                    ),
            }),
            zod.object({
                true_is_failure: zod
                    .boolean()
                    .nullish()
                    .describe(
                        'Whether true means failure. False, omitted, or null means true passes in offline evaluations.'
                    ),
                true_label: zod.string().optional().describe('Optional label for a true value.'),
                false_label: zod.string().optional().describe('Optional label for a false value.'),
            }),
        ])
        .optional()
        .describe('Output configuration to check literal categories and composite scoring rules.'),
})

/**
 *
 * Generate an AI-powered summary of an LLM trace or event.
 *
 * This endpoint analyzes the provided trace/event, generates a line-numbered text
 * representation, and uses an LLM to create a concise summary with line references.
 *
 * **Two ways to use this endpoint:**
 *
 * 1. **By ID (recommended):** Pass `trace_id` or `generation_id` with an optional `date_from`/`date_to`.
 *    The backend fetches the data automatically. `summarize_type` is inferred.
 * 2. **By data:** Pass the full trace/event data blob in `data` with `summarize_type`.
 *    This is how the frontend uses it.
 *
 * **Summary Format:**
 * - Title (concise, max 10 words)
 * - Mermaid flow diagram showing the main flow
 * - 3-10 summary bullets with line references
 * - "Interesting Notes" section for failures, successes, or unusual patterns
 * - Line references in [L45] or [L45-52] format pointing to relevant sections
 *
 * The response includes the structured summary, the text representation, and metadata.
 *
 */
export const LlmAnalyticsSummarizationCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsSummarizationCreateBodyModeDefault = `minimal`
export const llmAnalyticsSummarizationCreateBodyForceRefreshDefault = false
export const llmAnalyticsSummarizationCreateBodyCompactContextDefault = false

export const LlmAnalyticsSummarizationCreateBody = () => zod.object({
    summarize_type: zod
        .enum(['trace', 'event'])
        .describe('\* `trace` - trace\n\* `event` - event')
        .optional()
        .describe(
            'Type of entity to summarize. Inferred automatically when using trace_id or generation_id.\n\n\* `trace` - trace\n\* `event` - event'
        ),
    mode: zod
        .enum(['minimal', 'detailed'])
        .describe('\* `minimal` - minimal\n\* `detailed` - detailed')
        .default(llmAnalyticsSummarizationCreateBodyModeDefault)
        .describe(
            "Summary detail level: 'minimal' for 3-5 points, 'detailed' for 5-10 points\n\n\* `minimal` - minimal\n\* `detailed` - detailed"
        ),
    data: zod
        .unknown()
        .optional()
        .describe(
            'Data to summarize. For traces: {trace, hierarchy}. For events: {event}. Not required when using trace_id or generation_id.'
        ),
    force_refresh: zod
        .boolean()
        .default(llmAnalyticsSummarizationCreateBodyForceRefreshDefault)
        .describe('Force regenerate summary, bypassing cache'),
    compact_context: zod
        .boolean()
        .default(llmAnalyticsSummarizationCreateBodyCompactContextDefault)
        .describe(
            'Bound the input to a cost-conscious size instead of the full model context window. Use it when you summarize many traces at once and need only a short result such as the title.'
        ),
    model: zod.string().nullish().describe('LLM model to use (defaults based on provider)'),
    trace_id: zod
        .string()
        .optional()
        .describe(
            'Trace ID to summarize. The backend fetches the trace data automatically. Requires date_from for efficient lookup.'
        ),
    generation_id: zod
        .string()
        .optional()
        .describe(
            'Generation event UUID to summarize. The backend fetches the event data automatically. Requires date_from for efficient lookup.'
        ),
    date_from: zod
        .string()
        .nullish()
        .describe("Start of date range for ID-based lookup (e.g. '-7d' or '2026-01-01'). Defaults to -30d."),
    date_to: zod.string().nullish().describe('End of date range for ID-based lookup. Defaults to now.'),
})

export const LlmAnalyticsTraceReviewsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsTraceReviewsListQueryParams = () => zod.object({
    definition_id: zod.string().optional().describe('Filter by a stable scorer definition ID.'),
    definition_id__in: zod
        .string()
        .optional()
        .describe('Filter by multiple scorer definition IDs separated by commas.'),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    order_by: zod.string().optional().describe('Order by `updated_at` or `created_at`.'),
    search: zod.string().optional().describe('Search trace IDs and comments.'),
    trace_id: zod.string().optional().describe('Filter by an exact trace ID.'),
    trace_id__in: zod.string().optional().describe('Filter by multiple trace IDs separated by commas.'),
})

export const LlmAnalyticsTraceReviewsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsTraceReviewsCreateBodyTraceIdMax = 255

export const llmAnalyticsTraceReviewsCreateBodyScoresItemCategoricalValuesItemMax = 128

export const llmAnalyticsTraceReviewsCreateBodyScoresItemNumericValueRegExp = new RegExp('^-?\\d{0,6}(?:\\.\\d{0,6})?$')

export const LlmAnalyticsTraceReviewsCreateBody = () => zod.object({
    trace_id: zod
        .string()
        .max(llmAnalyticsTraceReviewsCreateBodyTraceIdMax)
        .describe('Trace ID for the review. Only one active review can exist per trace and team.'),
    comment: zod.string().nullish().describe('Optional comment or reasoning for the review.'),
    scores: zod
        .array(
            zod.object({
                definition_id: zod.string().describe('Stable scorer definition ID.'),
                definition_version_id: zod
                    .string()
                    .nullish()
                    .describe("Optional immutable scorer version ID. Defaults to the scorer's current version."),
                categorical_values: zod
                    .array(zod.string().max(llmAnalyticsTraceReviewsCreateBodyScoresItemCategoricalValuesItemMax))
                    .min(1)
                    .nullish()
                    .describe('Categorical option keys selected for this score.'),
                numeric_value: zod
                    .stringFormat('decimal', llmAnalyticsTraceReviewsCreateBodyScoresItemNumericValueRegExp)
                    .nullish()
                    .describe('Numeric value selected for this score.'),
                boolean_value: zod.boolean().nullish().describe('Boolean value selected for this score.'),
            })
        )
        .optional()
        .describe('Full desired score set for this review. Omit scorers you want to leave blank.'),
    queue_id: zod
        .string()
        .nullish()
        .describe(
            'Optional review queue ID for queue-context saves. When provided, the matching pending queue item is cleared after the review is saved. If omitted, any pending queue item for the same trace is cleared.'
        ),
})

export const LlmAnalyticsTraceReviewsRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this trace review.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmAnalyticsTraceReviewsPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this trace review.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmAnalyticsTraceReviewsPartialUpdateBodyTraceIdMax = 255

export const llmAnalyticsTraceReviewsPartialUpdateBodyScoresItemCategoricalValuesItemMax = 128

export const llmAnalyticsTraceReviewsPartialUpdateBodyScoresItemNumericValueRegExp = new RegExp(
    '^-?\\d{0,6}(?:\\.\\d{0,6})?$'
)

export const LlmAnalyticsTraceReviewsPartialUpdateBody = () => zod.object({
    trace_id: zod
        .string()
        .max(llmAnalyticsTraceReviewsPartialUpdateBodyTraceIdMax)
        .optional()
        .describe('Trace ID for the review. Only one active review can exist per trace and team.'),
    comment: zod.string().nullish().describe('Optional comment or reasoning for the review.'),
    scores: zod
        .array(
            zod.object({
                definition_id: zod.string().describe('Stable scorer definition ID.'),
                definition_version_id: zod
                    .string()
                    .nullish()
                    .describe("Optional immutable scorer version ID. Defaults to the scorer's current version."),
                categorical_values: zod
                    .array(
                        zod.string().max(llmAnalyticsTraceReviewsPartialUpdateBodyScoresItemCategoricalValuesItemMax)
                    )
                    .min(1)
                    .nullish()
                    .describe('Categorical option keys selected for this score.'),
                numeric_value: zod
                    .stringFormat('decimal', llmAnalyticsTraceReviewsPartialUpdateBodyScoresItemNumericValueRegExp)
                    .nullish()
                    .describe('Numeric value selected for this score.'),
                boolean_value: zod.boolean().nullish().describe('Boolean value selected for this score.'),
            })
        )
        .optional()
        .describe('Full desired score set for this review. Omit scorers you want to leave blank.'),
    queue_id: zod
        .string()
        .nullish()
        .describe(
            'Optional review queue ID for queue-context saves. When provided, the matching pending queue item is cleared after the review is saved. If omitted, any pending queue item for the same trace is cleared.'
        ),
})

export const LlmAnalyticsTraceReviewsDestroyParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this trace review.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmPromptsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmPromptsListQueryArchivedDefault = false
export const llmPromptsListQueryContentDefault = `full`
export const llmPromptsListQueryLabelMax = 128

export const llmPromptsListQueryOrderByDefault = `-created_at`

export const llmPromptsListQueryResolveDefault = true

export const LlmPromptsListQueryParams = () => zod.object({
    archived: zod
        .boolean()
        .default(llmPromptsListQueryArchivedDefault)
        .describe(
            'Return archived prompts instead of active ones. Each archived prompt appears once, at its most recent version.'
        ),
    content: zod
        .enum(['full', 'preview', 'none'])
        .default(llmPromptsListQueryContentDefault)
        .describe(
            "Controls how much prompt content is included in the response. 'full' includes the full prompt, 'preview' includes a short prompt_preview, and 'none' omits prompt content entirely. The config field is only included with 'full'. The outline field is always included.\n\n\* `full` - full\n\* `preview` - preview\n\* `none` - none"
        ),
    created_by_id: zod.number().optional().describe('Filter prompts by the ID of the user who created them.'),
    label: zod
        .string()
        .min(1)
        .max(llmPromptsListQueryLabelMax)
        .optional()
        .describe(
            "Return each prompt at the version this label points to, e.g. 'production'. Prompts that do not carry the label are omitted. If omitted, the latest version of every prompt is returned."
        ),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    order_by: zod
        .string()
        .min(1)
        .default(llmPromptsListQueryOrderByDefault)
        .describe(
            "Field to sort the prompt list by. Prefix with '-' for descending order.\n\n\* `name` - name\n\* `-name` - -name\n\* `created_at` - created_at\n\* `-created_at` - -created_at\n\* `updated_at` - updated_at\n\* `-updated_at` - -updated_at\n\* `version` - version\n\* `-version` - -version\n\* `latest_version` - latest_version\n\* `-latest_version` - -latest_version\n\* `version_count` - version_count\n\* `-version_count` - -version_count\n\* `first_version_created_at` - first_version_created_at\n\* `-first_version_created_at` - -first_version_created_at\n\* `prompt_size_bytes` - prompt_size_bytes\n\* `-prompt_size_bytes` - -prompt_size_bytes"
        ),
    resolve: zod
        .boolean()
        .default(llmPromptsListQueryResolveDefault)
        .describe(
            "Replace @@@prompt:...@@@ references with the referenced prompts' content in labeled results with full content. Set to false to get the raw text with the reference tags."
        ),
    search: zod.string().optional().describe('Optional substring filter applied to prompt names and prompt content.'),
})

export const LlmPromptsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmPromptsCreateBodyNameMax = 255

export const llmPromptsCreateBodyVersionDescriptionMax = 400

export const LlmPromptsCreateBody = () => zod.object({
    name: zod
        .string()
        .max(llmPromptsCreateBodyNameMax)
        .describe('Unique prompt name using letters, numbers, hyphens, and underscores only.'),
    prompt: zod.unknown().describe('Prompt payload as JSON or string data.'),
    config: zod
        .looseObject({})
        .nullish()
        .describe(
            "Optional JSON object with model parameters or any agent configuration (e.g. model, temperature, tools). Versioned with the prompt and returned as-is when fetching it. Don't store secrets here: config is returned to anyone who can read the prompt."
        ),
    version_description: zod
        .string()
        .max(llmPromptsCreateBodyVersionDescriptionMax)
        .nullish()
        .describe('Optional note describing what changed in this version. Set when the version is published.'),
})

export const llmPromptsNameRetrievePathPromptNameRegExp = new RegExp('^[^\/]+$')

export const LlmPromptsNameRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    prompt_name: zod.string().regex(llmPromptsNameRetrievePathPromptNameRegExp),
})

export const llmPromptsNameRetrieveQueryContentDefault = `full`
export const llmPromptsNameRetrieveQueryLabelMax = 128

export const llmPromptsNameRetrieveQueryResolveDefault = true

export const LlmPromptsNameRetrieveQueryParams = () => zod.object({
    content: zod
        .enum(['full', 'preview', 'none'])
        .default(llmPromptsNameRetrieveQueryContentDefault)
        .describe(
            "Controls how much prompt content is included in the response. 'full' includes the full prompt, 'preview' includes a short prompt_preview, and 'none' omits prompt content entirely. The config field is only included with 'full'. The outline field is always included.\n\n\* `full` - full\n\* `preview` - preview\n\* `none` - none"
        ),
    label: zod
        .string()
        .min(1)
        .max(llmPromptsNameRetrieveQueryLabelMax)
        .optional()
        .describe(
            "Fetch the version this label currently points to, e.g. 'production'. Lowercase letters, numbers, dots, hyphens and underscores. Mutually exclusive with version."
        ),
    resolve: zod
        .boolean()
        .default(llmPromptsNameRetrieveQueryResolveDefault)
        .describe(
            "Replace @@@prompt:...@@@ references with the referenced prompts' content before returning. Set to false to get the raw text with the reference tags, e.g. for editing or export. Only applies when content is 'full'."
        ),
    version: zod
        .number()
        .min(1)
        .optional()
        .describe('Specific prompt version to fetch. If omitted, the latest version is returned.'),
})

export const llmPromptsNamePartialUpdatePathPromptNameRegExp = new RegExp('^[^\/]+$')

export const LlmPromptsNamePartialUpdateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    prompt_name: zod.string().regex(llmPromptsNamePartialUpdatePathPromptNameRegExp),
})

export const llmPromptsNamePartialUpdateBodyVersionDescriptionMax = 400

export const LlmPromptsNamePartialUpdateBody = () => zod.object({
    prompt: zod
        .unknown()
        .optional()
        .describe('Full prompt payload to publish as a new version. Mutually exclusive with edits.'),
    edits: zod
        .array(
            zod.object({
                old: zod.string().describe('Text to find in the current prompt. Must match exactly once.'),
                new: zod.string().describe('Replacement text.'),
            })
        )
        .optional()
        .describe(
            "List of find\/replace operations to apply to the current prompt version. Each edit's 'old' text must match exactly once. Edits are applied sequentially. Mutually exclusive with prompt."
        ),
    config: zod
        .looseObject({})
        .nullish()
        .describe(
            "JSON object with model parameters or any agent configuration to store with this version. If omitted, the current version's config is carried forward; pass null to clear it. Can be combined with either prompt or edits. Don't store secrets here: config is returned to anyone who can read the prompt."
        ),
    base_version: zod
        .number()
        .min(1)
        .optional()
        .describe('Latest version you are editing from. Used for optimistic concurrency checks.'),
    version_description: zod
        .string()
        .max(llmPromptsNamePartialUpdateBodyVersionDescriptionMax)
        .optional()
        .describe('Optional note describing what changed in this version. Shown in the version history.'),
})

export const llmPromptsNameDuplicateCreatePathPromptNameRegExp = new RegExp('^[^\/]+$')

export const LlmPromptsNameDuplicateCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    prompt_name: zod.string().regex(llmPromptsNameDuplicateCreatePathPromptNameRegExp),
})

export const llmPromptsNameDuplicateCreateBodyNewNameMax = 255

export const LlmPromptsNameDuplicateCreateBody = () => zod.object({
    new_name: zod
        .string()
        .max(llmPromptsNameDuplicateCreateBodyNewNameMax)
        .describe(
            'Name for the duplicated prompt. Must be unique and use only letters, numbers, hyphens, and underscores.'
        ),
})

export const llmPromptsNameLabelsUpdatePathLabelNameRegExp = new RegExp('^[^\/]+$')
export const llmPromptsNameLabelsUpdatePathPromptNameRegExp = new RegExp('^[^\/]+$')

export const LlmPromptsNameLabelsUpdateParams = () => zod.object({
    label_name: zod.string().regex(llmPromptsNameLabelsUpdatePathLabelNameRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    prompt_name: zod.string().regex(llmPromptsNameLabelsUpdatePathPromptNameRegExp),
})

export const LlmPromptsNameLabelsUpdateBody = () => zod.object({
    version: zod
        .number()
        .min(1)
        .describe(
            'Prompt version this label should point to. If the label already exists on another version of the prompt, it is moved there.'
        ),
})

export const llmPromptsNameLabelsDestroyPathLabelNameRegExp = new RegExp('^[^\/]+$')
export const llmPromptsNameLabelsDestroyPathPromptNameRegExp = new RegExp('^[^\/]+$')

export const LlmPromptsNameLabelsDestroyParams = () => zod.object({
    label_name: zod.string().regex(llmPromptsNameLabelsDestroyPathLabelNameRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    prompt_name: zod.string().regex(llmPromptsNameLabelsDestroyPathPromptNameRegExp),
})
