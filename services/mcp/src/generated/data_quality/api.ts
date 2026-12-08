/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 12 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Create a check on the table, view or metric named by subject_type and subject_uuid, or refine the one already carrying the same fingerprint. Re-creating a semantically identical check returns 200 and the existing row, never a duplicate.
 */
export const DataQualityChecksCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const dataQualityChecksCreateBodyNameOneMax = 128

export const dataQualityChecksCreateBodyNameOneRegExp = new RegExp('^[A-Za-z][A-Za-z0-9_]\*$')
export const dataQualityChecksCreateBodyNameTwoMax = 0

export const dataQualityChecksCreateBodyColumnNameMax = 400

export const dataQualityChecksCreateBodyAiModelMax = 128

export const dataQualityChecksCreateBodyConfidenceMin = 0
export const dataQualityChecksCreateBodyConfidenceMax = 1

export const DataQualityChecksCreateBody = () => zod
    .object({
        name: zod
            .union([
                zod.string().max(dataQualityChecksCreateBodyNameOneMax).regex(dataQualityChecksCreateBodyNameOneRegExp),
                zod.string().max(dataQualityChecksCreateBodyNameTwoMax),
            ])
            .optional()
            .describe('Optional identifier-safe handle, unique per project. Omit to address the check by id.'),
        description: zod.string().optional().describe('Why this check exists and what a failure means.'),
        subject_type: zod
            .enum(['table', 'view', 'metric', 'posthog_table'])
            .describe('\* `table` - table\n\* `view` - view\n\* `metric` - metric\n\* `posthog_table` - posthog_table')
            .describe(
                "Kind of object to check: 'table', 'view', 'metric', or 'posthog_table'.\n\n\* `table` - table\n\* `view` - view\n\* `metric` - metric\n\* `posthog_table` - posthog_table"
            ),
        subject_uuid: zod.string().describe('Id of the table, view, metric, or PostHog table to check.'),
        column_name: zod
            .string()
            .max(dataQualityChecksCreateBodyColumnNameMax)
            .optional()
            .describe('Column the check applies to. Omit for table-scoped types like row_count.'),
        check_type: zod
            .enum(['not_null', 'unique', 'accepted_values', 'relationships', 'row_count', 'freshness', 'custom_sql'])
            .describe(
                '\* `not_null` - not_null\n\* `unique` - unique\n\* `accepted_values` - accepted_values\n\* `relationships` - relationships\n\* `row_count` - row_count\n\* `freshness` - freshness\n\* `custom_sql` - custom_sql'
            )
            .describe(
                'Which assertion to make. Determines the shape of config; see \/check_types\/.\n\n\* `not_null` - not_null\n\* `unique` - unique\n\* `accepted_values` - accepted_values\n\* `relationships` - relationships\n\* `row_count` - row_count\n\* `freshness` - freshness\n\* `custom_sql` - custom_sql'
            ),
        config: zod
            .record(zod.string(), zod.unknown())
            .optional()
            .describe("Type-specific configuration, validated against the check type's JSON schema."),
        severity: zod
            .enum(['error', 'warn'])
            .optional()
            .describe(
                "'error' failures mark the subject failing and notify; 'warn' failures only surface.\n\n\* `error` - error\n\* `warn` - warn"
            ),
        enabled: zod.boolean().optional().describe('Disabled checks are never run by any trigger.'),
        tags: zod.array(zod.string()).optional().describe('Free-form string labels for grouping and filtering.'),
        created_source: zod
            .enum(['user', 'ai_generated'])
            .describe('\* `user` - user\n\* `ai_generated` - ai_generated')
            .optional()
            .describe(
                "Whether a human ('user') or an agent ('ai_generated') authored this check.\n\n\* `user` - user\n\* `ai_generated` - ai_generated"
            ),
        ai_model: zod
            .string()
            .max(dataQualityChecksCreateBodyAiModelMax)
            .optional()
            .describe('Model that generated the check, if AI-authored.'),
        confidence: zod
            .number()
            .min(dataQualityChecksCreateBodyConfidenceMin)
            .max(dataQualityChecksCreateBodyConfidenceMax)
            .nullish()
            .describe("AI author's confidence in the check, 0-1."),
        reasoning: zod.string().optional().describe("AI author's reasoning, surfaced as review context."),
    })
    .describe("The create body, where the subject is named for the only time in a check's life.")

/**
 * Edit this check in place, including what it asserts (check_type, column_name, config). The subject it audits is fixed, and the check keeps its id, run history, latest status, and latest run time. A definition or name already held by another active check comes back as a field error, with nothing written.
 */
export const DataQualityChecksPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this data quality check.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const dataQualityChecksPartialUpdateBodyNameOneMax = 128

export const dataQualityChecksPartialUpdateBodyNameOneRegExp = new RegExp('^[A-Za-z][A-Za-z0-9_]\*$')
export const dataQualityChecksPartialUpdateBodyNameTwoMax = 0

export const dataQualityChecksPartialUpdateBodyColumnNameMax = 400

export const dataQualityChecksPartialUpdateBodyAiModelMax = 128

export const dataQualityChecksPartialUpdateBodyConfidenceMin = 0
export const dataQualityChecksPartialUpdateBodyConfidenceMax = 1

export const DataQualityChecksPartialUpdateBody = () => zod
    .object({
        name: zod
            .union([
                zod
                    .string()
                    .max(dataQualityChecksPartialUpdateBodyNameOneMax)
                    .regex(dataQualityChecksPartialUpdateBodyNameOneRegExp),
                zod.string().max(dataQualityChecksPartialUpdateBodyNameTwoMax),
            ])
            .optional()
            .describe('Optional identifier-safe handle, unique per project. Omit to address the check by id.'),
        description: zod.string().optional().describe('Why this check exists and what a failure means.'),
        column_name: zod
            .string()
            .max(dataQualityChecksPartialUpdateBodyColumnNameMax)
            .optional()
            .describe('Column the check applies to. Omit for table-scoped types like row_count.'),
        check_type: zod
            .enum(['not_null', 'unique', 'accepted_values', 'relationships', 'row_count', 'freshness', 'custom_sql'])
            .describe(
                '\* `not_null` - not_null\n\* `unique` - unique\n\* `accepted_values` - accepted_values\n\* `relationships` - relationships\n\* `row_count` - row_count\n\* `freshness` - freshness\n\* `custom_sql` - custom_sql'
            )
            .optional()
            .describe(
                'Which assertion to make. Determines the shape of config; see \/check_types\/.\n\n\* `not_null` - not_null\n\* `unique` - unique\n\* `accepted_values` - accepted_values\n\* `relationships` - relationships\n\* `row_count` - row_count\n\* `freshness` - freshness\n\* `custom_sql` - custom_sql'
            ),
        config: zod
            .record(zod.string(), zod.unknown())
            .optional()
            .describe("Type-specific configuration, validated against the check type's JSON schema."),
        severity: zod
            .enum(['error', 'warn'])
            .optional()
            .describe(
                "'error' failures mark the subject failing and notify; 'warn' failures only surface.\n\n\* `error` - error\n\* `warn` - warn"
            ),
        enabled: zod.boolean().optional().describe('Disabled checks are never run by any trigger.'),
        tags: zod.array(zod.string()).optional().describe('Free-form string labels for grouping and filtering.'),
        created_source: zod
            .enum(['user', 'ai_generated'])
            .describe('\* `user` - user\n\* `ai_generated` - ai_generated')
            .optional()
            .describe(
                "Whether a human ('user') or an agent ('ai_generated') authored this check.\n\n\* `user` - user\n\* `ai_generated` - ai_generated"
            ),
        ai_model: zod
            .string()
            .max(dataQualityChecksPartialUpdateBodyAiModelMax)
            .optional()
            .describe('Model that generated the check, if AI-authored.'),
        confidence: zod
            .number()
            .min(dataQualityChecksPartialUpdateBodyConfidenceMin)
            .max(dataQualityChecksPartialUpdateBodyConfidenceMax)
            .nullish()
            .describe("AI author's confidence in the check, 0-1."),
        reasoning: zod.string().optional().describe("AI author's reasoning, surfaced as review context."),
    })
    .describe(
        'A check as it reads back, and everything an edit may change about it.\n\nThe subject is not one of those: it is writable only on ``DataQualityCheckCreate``.'
    )

/**
 * Every check in the project: authoring, running, results, health, and schedules.
 */
export const DataQualityChecksDestroyParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this data quality check.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Run this check now. Returns the suite run to poll for the report. Each caller can send 20 run requests a minute and 60 an hour, and each project 180 an hour, counted across this endpoint and POST data_quality_runs, whatever the response. To run every check on a subject, call POST data_quality_runs with subject_type and subject_uuid. That counts as one request.
 */
export const DataQualityChecksRunCreateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this data quality check.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Recent run history for this check, newest first.
 */
export const DataQualityChecksRunsListParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this data quality check.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * The check types this project can author, with the JSON schema of each type's config. Pass subject_type to narrow it to the types that kind of subject supports.
 */
export const DataQualityChecksCheckTypesListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const DataQualityChecksCheckTypesListQueryParams = () => zod.object({
    subject_type: zod
        .enum(['metric', 'posthog_table', 'table', 'view'])
        .optional()
        .describe("Kind of object being checked: 'table', 'view', 'metric', or 'posthog_table'."),
})

/**
 * Change how often this subject's checks run, or stop running them automatically. Name the subject with subject_type and subject_uuid in the body.
 */
export const DataQualityChecksSchedulePartialUpdateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const DataQualityChecksSchedulePartialUpdateBody = () => zod
    .object({
        subject_type: zod
            .enum(['table', 'view', 'metric', 'posthog_table'])
            .describe('\* `table` - table\n\* `view` - view\n\* `metric` - metric\n\* `posthog_table` - posthog_table')
            .optional()
            .describe(
                "Kind of object: 'table', 'view', 'metric', or 'posthog_table'.\n\n\* `table` - table\n\* `view` - view\n\* `metric` - metric\n\* `posthog_table` - posthog_table"
            ),
        subject_uuid: zod.string().optional().describe('Id of the table, view, metric, or PostHog table.'),
        interval: zod
            .enum(['1hour', '6hour', '12hour', '24hour', '7day'])
            .describe(
                '\* `1hour` - 1hour\n\* `6hour` - 6hour\n\* `12hour` - 12hour\n\* `24hour` - 24hour\n\* `7day` - 7day'
            )
            .optional()
            .describe(
                'How often all enabled checks on the subject run.\n\n\* `1hour` - 1hour\n\* `6hour` - 6hour\n\* `12hour` - 12hour\n\* `24hour` - 24hour\n\* `7day` - 7day'
            ),
        enabled: zod.boolean().optional().describe('Whether checks run automatically on this schedule.'),
    })
    .describe("Which subject's schedule to change, and what to change about it.")

/**
 * Everything in this project you can author a check on, with each subject's columns. Filter by subject_type or search, and page with limit and offset.
 */
export const DataQualityChecksSubjectsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const dataQualityChecksSubjectsListQueryIncludeColumnsDefault = true
export const dataQualityChecksSubjectsListQueryLimitMax = 1000

export const dataQualityChecksSubjectsListQueryOffsetDefault = 0
export const dataQualityChecksSubjectsListQueryOffsetMin = 0

export const DataQualityChecksSubjectsListQueryParams = () => zod.object({
    include_columns: zod
        .boolean()
        .default(dataQualityChecksSubjectsListQueryIncludeColumnsDefault)
        .describe(
            'Set to false to return an empty columns map for every subject. Use it to find a subject id without reading every column schema.'
        ),
    limit: zod
        .number()
        .min(1)
        .max(dataQualityChecksSubjectsListQueryLimitMax)
        .optional()
        .describe('Maximum number of subjects to return. Omit to return every match.'),
    offset: zod
        .number()
        .min(dataQualityChecksSubjectsListQueryOffsetMin)
        .default(dataQualityChecksSubjectsListQueryOffsetDefault)
        .describe(
            'Number of matching subjects to skip. Subjects are sorted by subject_type, then name. When a response has limit rows, call again with offset increased by limit to read the next page.'
        ),
    search: zod
        .string()
        .optional()
        .describe('Return only subjects whose name or display name contains this text, ignoring case.'),
    subject_type: zod
        .enum(['table', 'view', 'metric', 'posthog_table'])
        .optional()
        .describe(
            "Return only subjects of this kind: 'table', 'view', 'metric', or 'posthog_table'.\n\n\* `table` - table\n\* `view` - view\n\* `metric` - metric\n\* `posthog_table` - posthog_table"
        ),
})

/**
 * Run checks now: the ones named by check_ids, every enabled check on the subject named by subject_type and subject_uuid, or every enabled check in the project when neither is given. Returns the suite run to poll for the report. Each call counts as one run request, however many checks it runs and whatever the response. Each caller can send 20 run requests a minute and 60 an hour, and each project 180 an hour.
 */
export const DataQualityRunsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const DataQualityRunsCreateBody = () => zod
    .object({
        check_ids: zod
            .array(zod.string())
            .optional()
            .describe('Ids of the checks to run. Omit to run every enabled check in the project.'),
        subject_type: zod
            .enum(['table', 'view', 'metric', 'posthog_table'])
            .describe('\* `table` - table\n\* `view` - view\n\* `metric` - metric\n\* `posthog_table` - posthog_table')
            .optional()
            .describe(
                'Narrow the run to one subject. Pass subject_uuid with it. Ignored when check_ids is given.\n\n\* `table` - table\n\* `view` - view\n\* `metric` - metric\n\* `posthog_table` - posthog_table'
            ),
        subject_uuid: zod
            .string()
            .optional()
            .describe('Id of the subject to run every enabled check on. Pass subject_type with it.'),
    })
    .describe('What to run in a project-wide suite run.')

/**
 * List the alerts of the project that the caller can read.
 * @summary List alerts
 */
export const PlatformAlertsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const platformAlertsListQueryLimitMax = 1000

export const PlatformAlertsListQueryParams = () => zod.object({
    created_by: zod.string().optional().describe('Only alerts created by the user with this UUID.'),
    legacy_configuration_id: zod
        .string()
        .optional()
        .describe("Only the alert copied from, or created with, this source configuration, such as a logs alert's id."),
    limit: zod
        .number()
        .max(platformAlertsListQueryLimitMax)
        .optional()
        .describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    source_kind: zod
        .enum([
            'logs',
            'insight',
            'warehouse_source',
            'warehouse_destination',
            'metrics',
            'traces',
            'error_tracking',
            'data_quality',
        ])
        .optional()
        .describe(
            'Only alerts of this source kind, such as metrics. A kind the caller cannot read returns no alerts.\n\n\* `logs` - Logs\n\* `insight` - Insight\n\* `warehouse_source` - Warehouse source\n\* `warehouse_destination` - Warehouse destination\n\* `metrics` - Metrics\n\* `traces` - Traces\n\* `error_tracking` - Error tracking\n\* `data_quality` - Data quality'
        ),
})

/**
 * Create an alert on the platform. The request body depends on source_kind, which picks the source product and the shape of source_config. The alert notifies nobody until a destination is added.
 * @summary Create an alert
 */
export const PlatformAlertsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const platformAlertsCreateBodyOneNameDefault = `Untitled alert`
export const platformAlertsCreateBodyOneNameMax = 255

export const platformAlertsCreateBodyOneEnabledDefault = true
export const platformAlertsCreateBodyOneSourceConfigOneCheckIdsMax = 100

export const platformAlertsCreateBodyOneSourceConfigOneTagsMax = 50

export const platformAlertsCreateBodyOneSourceConfigOneMinSeverityDefault = `error`
export const platformAlertsCreateBodyOneGroupingOneMaxInstancesDefault = 100
export const platformAlertsCreateBodyOneGroupingOneMaxInstancesMax = 100

export const platformAlertsCreateBodyOneGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsCreateBodyOneEvaluationPeriodsDefault = 1
export const platformAlertsCreateBodyOneEvaluationPeriodsMax = 1441

export const platformAlertsCreateBodyOneDatapointsToAlarmDefault = 1
export const platformAlertsCreateBodyOneDatapointsToAlarmMax = 1441

export const platformAlertsCreateBodyOneCooldownMinutesDefault = 0
export const platformAlertsCreateBodyOneCooldownMinutesMin = 0
export const platformAlertsCreateBodyOneCooldownMinutesMax = 2147483647

export const platformAlertsCreateBodyOneSendResolvedDefault = true
export const platformAlertsCreateBodyTwoNameDefault = `Untitled alert`
export const platformAlertsCreateBodyTwoNameMax = 255

export const platformAlertsCreateBodyTwoEnabledDefault = true
export const platformAlertsCreateBodyTwoSourceConfigOneFiltersPropertiesMax = 20

export const platformAlertsCreateBodyTwoGroupingOneMaxInstancesDefault = 100
export const platformAlertsCreateBodyTwoGroupingOneMaxInstancesMax = 100

export const platformAlertsCreateBodyTwoGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsCreateBodyTwoEvaluationPeriodsDefault = 1
export const platformAlertsCreateBodyTwoEvaluationPeriodsMax = 1441

export const platformAlertsCreateBodyTwoDatapointsToAlarmDefault = 1
export const platformAlertsCreateBodyTwoDatapointsToAlarmMax = 1441

export const platformAlertsCreateBodyTwoCooldownMinutesDefault = 0
export const platformAlertsCreateBodyTwoCooldownMinutesMin = 0
export const platformAlertsCreateBodyTwoCooldownMinutesMax = 2147483647

export const platformAlertsCreateBodyTwoSendResolvedDefault = true
export const platformAlertsCreateBodyThreeNameDefault = `Untitled alert`
export const platformAlertsCreateBodyThreeNameMax = 255

export const platformAlertsCreateBodyThreeEnabledDefault = true
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoOperatorDefault = `exact`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoTypeDefault = `event`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemThreeTypeDefault = `person`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFourTypeDefault = `person_metadata`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFiveTypeDefault = `element`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSixTypeDefault = `event_metadata`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSevenTypeDefault = `session`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightKeyDefault = `id`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightOperatorDefault = `in`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightTypeDefault = `cohort`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemNineTypeDefault = `recording`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnezeroTypeDefault = `log_entry`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneoneTypeDefault = `group`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnetwoTypeDefault = `feature`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeOperatorDefault = `flag_evaluates_to`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeTypeDefault = `flag`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefourTypeDefault = `hogql`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefiveTypeDefault = `empty`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesixTypeDefault = `data_warehouse`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesevenTypeDefault = `data_warehouse_person_property`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneeightTypeDefault = `error_tracking_issue`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwozeroTypeDefault = `metric_attribute`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwotwoTypeDefault = `revenue_analytics`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwothreeTypeDefault = `account_custom_property`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofourTypeDefault = `workflow_variable`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneOperatorDefault = `exact`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneTypeDefault = `event`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemTwoTypeDefault = `person`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemThreeTypeDefault = `element`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFourTypeDefault = `feature`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFiveTypeDefault = `hogql`
export const platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveTypeDefault = `behavioral`
export const platformAlertsCreateBodyThreeSourceConfigOneConditionThresholdCountMin = 0
export const platformAlertsCreateBodyThreeSourceConfigOneConditionThresholdCountMax = 2147483647

export const platformAlertsCreateBodyThreeGroupingOneMaxInstancesDefault = 100
export const platformAlertsCreateBodyThreeGroupingOneMaxInstancesMax = 100

export const platformAlertsCreateBodyThreeGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsCreateBodyThreeEvaluationPeriodsDefault = 1
export const platformAlertsCreateBodyThreeEvaluationPeriodsMax = 1441

export const platformAlertsCreateBodyThreeDatapointsToAlarmDefault = 1
export const platformAlertsCreateBodyThreeDatapointsToAlarmMax = 1441

export const platformAlertsCreateBodyThreeCooldownMinutesDefault = 0
export const platformAlertsCreateBodyThreeCooldownMinutesMin = 0
export const platformAlertsCreateBodyThreeCooldownMinutesMax = 2147483647

export const platformAlertsCreateBodyThreeSendResolvedDefault = true
export const platformAlertsCreateBodyFourNameDefault = `Untitled alert`
export const platformAlertsCreateBodyFourNameMax = 255

export const platformAlertsCreateBodyFourEnabledDefault = true
export const platformAlertsCreateBodyFourSourceConfigOneQueryMax = 10000

export const platformAlertsCreateBodyFourSourceConfigOneConditionKindDefault = `threshold`
export const platformAlertsCreateBodyFourGroupingOneMaxInstancesDefault = 100
export const platformAlertsCreateBodyFourGroupingOneMaxInstancesMax = 100

export const platformAlertsCreateBodyFourGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsCreateBodyFourEvaluationPeriodsDefault = 1
export const platformAlertsCreateBodyFourEvaluationPeriodsMax = 1441

export const platformAlertsCreateBodyFourDatapointsToAlarmDefault = 1
export const platformAlertsCreateBodyFourDatapointsToAlarmMax = 1441

export const platformAlertsCreateBodyFourCooldownMinutesDefault = 0
export const platformAlertsCreateBodyFourCooldownMinutesMin = 0
export const platformAlertsCreateBodyFourCooldownMinutesMax = 2147483647

export const platformAlertsCreateBodyFourSendResolvedDefault = true
export const platformAlertsCreateBodyFiveNameDefault = `Untitled alert`
export const platformAlertsCreateBodyFiveNameMax = 255

export const platformAlertsCreateBodyFiveEnabledDefault = true
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoOperatorDefault = `exact`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoTypeDefault = `event`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemThreeTypeDefault = `person`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFourTypeDefault = `person_metadata`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFiveTypeDefault = `element`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSixTypeDefault = `event_metadata`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSevenTypeDefault = `session`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightKeyDefault = `id`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightOperatorDefault = `in`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightTypeDefault = `cohort`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemNineTypeDefault = `recording`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnezeroTypeDefault = `log_entry`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneoneTypeDefault = `group`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnetwoTypeDefault = `feature`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeOperatorDefault = `flag_evaluates_to`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeTypeDefault = `flag`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefourTypeDefault = `hogql`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefiveTypeDefault = `empty`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesixTypeDefault = `data_warehouse`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesevenTypeDefault = `data_warehouse_person_property`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneeightTypeDefault = `error_tracking_issue`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwozeroTypeDefault = `metric_attribute`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwotwoTypeDefault = `revenue_analytics`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwothreeTypeDefault = `account_custom_property`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofourTypeDefault = `workflow_variable`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneOperatorDefault = `exact`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneTypeDefault = `event`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemTwoTypeDefault = `person`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemThreeTypeDefault = `element`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFourTypeDefault = `feature`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFiveTypeDefault = `hogql`
export const platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveTypeDefault = `behavioral`
export const platformAlertsCreateBodyFiveSourceConfigOneConditionThresholdMin = 0

export const platformAlertsCreateBodyFiveGroupingOneMaxInstancesDefault = 100
export const platformAlertsCreateBodyFiveGroupingOneMaxInstancesMax = 100

export const platformAlertsCreateBodyFiveGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsCreateBodyFiveEvaluationPeriodsDefault = 1
export const platformAlertsCreateBodyFiveEvaluationPeriodsMax = 1441

export const platformAlertsCreateBodyFiveDatapointsToAlarmDefault = 1
export const platformAlertsCreateBodyFiveDatapointsToAlarmMax = 1441

export const platformAlertsCreateBodyFiveCooldownMinutesDefault = 0
export const platformAlertsCreateBodyFiveCooldownMinutesMin = 0
export const platformAlertsCreateBodyFiveCooldownMinutesMax = 2147483647

export const platformAlertsCreateBodyFiveSendResolvedDefault = true
export const platformAlertsCreateBodySixNameDefault = `Untitled alert`
export const platformAlertsCreateBodySixNameMax = 255

export const platformAlertsCreateBodySixEnabledDefault = true
export const platformAlertsCreateBodySixSourceConfigOneDestinationIdsMax = 100

export const platformAlertsCreateBodySixSourceConfigOneEmailProjectMembersDefault = false
export const platformAlertsCreateBodySixGroupingOneMaxInstancesDefault = 100
export const platformAlertsCreateBodySixGroupingOneMaxInstancesMax = 100

export const platformAlertsCreateBodySixGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsCreateBodySixEvaluationPeriodsDefault = 1
export const platformAlertsCreateBodySixEvaluationPeriodsMax = 1441

export const platformAlertsCreateBodySixDatapointsToAlarmDefault = 1
export const platformAlertsCreateBodySixDatapointsToAlarmMax = 1441

export const platformAlertsCreateBodySixCooldownMinutesDefault = 0
export const platformAlertsCreateBodySixCooldownMinutesMin = 0
export const platformAlertsCreateBodySixCooldownMinutesMax = 2147483647

export const platformAlertsCreateBodySixSendResolvedDefault = true
export const platformAlertsCreateBodySevenNameDefault = `Untitled alert`
export const platformAlertsCreateBodySevenNameMax = 255

export const platformAlertsCreateBodySevenEnabledDefault = true
export const platformAlertsCreateBodySevenSourceConfigOneSourceIdsMax = 100

export const platformAlertsCreateBodySevenSourceConfigOneGroupByDefault = `source`
export const platformAlertsCreateBodySevenSourceConfigOneIncludeBillingLimitsDefault = false
export const platformAlertsCreateBodySevenSourceConfigOneEmailProjectMembersDefault = false
export const platformAlertsCreateBodySevenGroupingOneMaxInstancesDefault = 100
export const platformAlertsCreateBodySevenGroupingOneMaxInstancesMax = 100

export const platformAlertsCreateBodySevenGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsCreateBodySevenEvaluationPeriodsDefault = 1
export const platformAlertsCreateBodySevenEvaluationPeriodsMax = 1441

export const platformAlertsCreateBodySevenDatapointsToAlarmDefault = 1
export const platformAlertsCreateBodySevenDatapointsToAlarmMax = 1441

export const platformAlertsCreateBodySevenCooldownMinutesDefault = 0
export const platformAlertsCreateBodySevenCooldownMinutesMin = 0
export const platformAlertsCreateBodySevenCooldownMinutesMax = 2147483647

export const platformAlertsCreateBodySevenSendResolvedDefault = true

export const PlatformAlertsCreateBody = () => zod.union([
    zod
        .object({
            source_kind: zod
                .enum(['data_quality'])
                .describe('Product whose data the alert evaluates. It cannot change after the create.'),
            name: zod
                .string()
                .max(platformAlertsCreateBodyOneNameMax)
                .default(platformAlertsCreateBodyOneNameDefault)
                .describe("Human-readable name of the alert. Defaults to 'Untitled alert'."),
            enabled: zod
                .boolean()
                .default(platformAlertsCreateBodyOneEnabledDefault)
                .describe('Whether the alert is evaluated on schedule. Defaults to true.'),
            source_config: zod
                .object({
                    check_ids: zod
                        .array(zod.string())
                        .max(platformAlertsCreateBodyOneSourceConfigOneCheckIdsMax)
                        .optional()
                        .describe(
                            'Checks the alert watches. With tags, a check matches when it is listed here or carries one of the tags. Both empty watches every check in the project, including checks added later. The grouping must be by_result_labels with keys [check_id].'
                        ),
                    tags: zod
                        .array(zod.string())
                        .max(platformAlertsCreateBodyOneSourceConfigOneTagsMax)
                        .optional()
                        .describe('Watches every check that carries one of these tags. Matching ignores case.'),
                    min_severity: zod
                        .enum(['error', 'warn'])
                        .default(platformAlertsCreateBodyOneSourceConfigOneMinSeverityDefault)
                        .describe(
                            'error alerts only on error-severity checks. warn also alerts on warn-severity checks.'
                        ),
                })
                .describe(
                    'Settings for a data_quality alert. The bound the alert is evaluated against is under condition.'
                ),
            grouping: zod
                .object({
                    mode: zod
                        .enum(['single', 'by_result_labels'])
                        .describe('\* `single` - Single\n\* `by_result_labels` - By result labels')
                        .describe(
                            'single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.\n\n\* `single` - Single\n\* `by_result_labels` - By result labels'
                        ),
                    keys: zod
                        .array(zod.string())
                        .optional()
                        .describe(
                            'Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message.'
                        ),
                    max_instances: zod
                        .number()
                        .min(1)
                        .max(platformAlertsCreateBodyOneGroupingOneMaxInstancesMax)
                        .default(platformAlertsCreateBodyOneGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsCreateBodyOneGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances. Defaults to mode single.'),
            schedule_restriction: zod
                .union([
                    zod.object({
                        blocked_windows: zod
                            .array(
                                zod.object({
                                    start: zod
                                        .string()
                                        .describe(
                                            'Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)).'
                                        ),
                                    end: zod
                                        .string()
                                        .describe(
                                            'End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally.'
                                        ),
                                })
                            )
                            .describe(
                                'Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyOneEvaluationPeriodsMax)
                .default(platformAlertsCreateBodyOneEvaluationPeriodsDefault)
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyOneDatapointsToAlarmMax)
                .default(platformAlertsCreateBodyOneDatapointsToAlarmDefault)
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsCreateBodyOneCooldownMinutesMin)
                .max(platformAlertsCreateBodyOneCooldownMinutesMax)
                .default(platformAlertsCreateBodyOneCooldownMinutesDefault)
                .describe('Minimum minutes between notifications for the same alert. Defaults to 0.'),
            send_resolved: zod
                .boolean()
                .default(platformAlertsCreateBodyOneSendResolvedDefault)
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true.'
                ),
            labels: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Labels that say who owns the alert and how urgent it is, such as {\"team\": \"checkout\", \"severity\": \"critical\"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.'
                ),
            annotations: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Context for whoever responds, such as {\"runbook_url\": \"https:\/\/...\"}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https:\/\/.'
                ),
        })
        .describe('The settings of a new alert. Every one but source_config has a default, which is stored.'),
    zod
        .object({
            source_kind: zod
                .enum(['error_tracking'])
                .describe('Product whose data the alert evaluates. It cannot change after the create.'),
            name: zod
                .string()
                .max(platformAlertsCreateBodyTwoNameMax)
                .default(platformAlertsCreateBodyTwoNameDefault)
                .describe("Human-readable name of the alert. Defaults to 'Untitled alert'."),
            enabled: zod
                .boolean()
                .default(platformAlertsCreateBodyTwoEnabledDefault)
                .describe('Whether the alert is evaluated on schedule. Defaults to true.'),
            source_config: zod
                .object({
                    filters: zod
                        .object({
                            properties: zod
                                .array(zod.record(zod.string(), zod.unknown()))
                                .max(platformAlertsCreateBodyTwoSourceConfigOneFiltersPropertiesMax)
                                .optional()
                                .describe(
                                    'Property filters on the exception event. Every filter must match. At most 20 filters.'
                                ),
                        })
                        .optional()
                        .describe('The issues and exceptions the alert announces.'),
                    condition: zod
                        .object({
                            triggers: zod
                                .array(zod.enum(['issue_created', 'issue_reopened', 'issue_assigned']))
                                .min(1)
                                .describe(
                                    'The issue changes the alert announces. Each matching change is announced once.'
                                ),
                        })
                        .describe('The issue changes the alert announces.'),
                })
                .describe(
                    'Settings for a error_tracking alert. The bound the alert is evaluated against is under condition.'
                ),
            grouping: zod
                .object({
                    mode: zod
                        .enum(['single', 'by_result_labels'])
                        .describe('\* `single` - Single\n\* `by_result_labels` - By result labels')
                        .describe(
                            'single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.\n\n\* `single` - Single\n\* `by_result_labels` - By result labels'
                        ),
                    keys: zod
                        .array(zod.string())
                        .optional()
                        .describe(
                            'Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message.'
                        ),
                    max_instances: zod
                        .number()
                        .min(1)
                        .max(platformAlertsCreateBodyTwoGroupingOneMaxInstancesMax)
                        .default(platformAlertsCreateBodyTwoGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsCreateBodyTwoGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances. Defaults to mode single.'),
            schedule_restriction: zod
                .union([
                    zod.object({
                        blocked_windows: zod
                            .array(
                                zod.object({
                                    start: zod
                                        .string()
                                        .describe(
                                            'Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)).'
                                        ),
                                    end: zod
                                        .string()
                                        .describe(
                                            'End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally.'
                                        ),
                                })
                            )
                            .describe(
                                'Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyTwoEvaluationPeriodsMax)
                .default(platformAlertsCreateBodyTwoEvaluationPeriodsDefault)
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyTwoDatapointsToAlarmMax)
                .default(platformAlertsCreateBodyTwoDatapointsToAlarmDefault)
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsCreateBodyTwoCooldownMinutesMin)
                .max(platformAlertsCreateBodyTwoCooldownMinutesMax)
                .default(platformAlertsCreateBodyTwoCooldownMinutesDefault)
                .describe('Minimum minutes between notifications for the same alert. Defaults to 0.'),
            send_resolved: zod
                .boolean()
                .default(platformAlertsCreateBodyTwoSendResolvedDefault)
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true.'
                ),
            labels: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Labels that say who owns the alert and how urgent it is, such as {\"team\": \"checkout\", \"severity\": \"critical\"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.'
                ),
            annotations: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Context for whoever responds, such as {\"runbook_url\": \"https:\/\/...\"}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https:\/\/.'
                ),
        })
        .describe('The settings of a new alert. Every one but source_config has a default, which is stored.'),
    zod
        .object({
            source_kind: zod
                .enum(['logs'])
                .describe('Product whose data the alert evaluates. It cannot change after the create.'),
            name: zod
                .string()
                .max(platformAlertsCreateBodyThreeNameMax)
                .default(platformAlertsCreateBodyThreeNameDefault)
                .describe("Human-readable name of the alert. Defaults to 'Untitled alert'."),
            enabled: zod
                .boolean()
                .default(platformAlertsCreateBodyThreeEnabledDefault)
                .describe('Whether the alert is evaluated on schedule. Defaults to true.'),
            source_config: zod
                .object({
                    filters: zod
                        .object({
                            filterGroup: zod
                                .union([
                                    zod.object({
                                        type: zod.enum(['AND', 'OR']),
                                        values: zod.array(
                                            zod.object({
                                                type: zod.enum(['AND', 'OR']),
                                                values: zod.array(
                                                    zod.union([
                                                        zod.unknown(),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod
                                                                .union([
                                                                    zod.enum([
                                                                        'exact',
                                                                        'is_not',
                                                                        'icontains',
                                                                        'not_icontains',
                                                                        'starts_with',
                                                                        'not_starts_with',
                                                                        'ends_with',
                                                                        'not_ends_with',
                                                                        'regex',
                                                                        'not_regex',
                                                                        'gt',
                                                                        'gte',
                                                                        'lt',
                                                                        'lte',
                                                                        'is_set',
                                                                        'is_not_set',
                                                                        'is_date_exact',
                                                                        'is_date_before',
                                                                        'is_date_after',
                                                                        'between',
                                                                        'not_between',
                                                                        'min',
                                                                        'max',
                                                                        'in',
                                                                        'not_in',
                                                                        'is_cleaned_path_exact',
                                                                        'is_cleaned_path_not_exact',
                                                                        'flag_evaluates_to',
                                                                        'semver_eq',
                                                                        'semver_neq',
                                                                        'semver_gt',
                                                                        'semver_gte',
                                                                        'semver_lt',
                                                                        'semver_lte',
                                                                        'semver_tilde',
                                                                        'semver_caret',
                                                                        'semver_wildcard',
                                                                        'icontains_multi',
                                                                        'not_icontains_multi',
                                                                    ]),
                                                                    zod.null(),
                                                                ])
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoOperatorDefault
                                                                ),
                                                            type: zod
                                                                .literal('event')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoTypeDefault
                                                                )
                                                                .describe('Event properties'),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('person')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemThreeTypeDefault
                                                                )
                                                                .describe('Person properties'),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('person_metadata')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFourTypeDefault
                                                                )
                                                                .describe(
                                                                    'Top-level columns on the persons table (e.g. created_at), not properties JSON'
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.enum(['tag_name', 'text', 'href', 'selector']),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('element')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFiveTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('event_metadata')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSixTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('session')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSevenTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            cohort_deleted: zod
                                                                .union([zod.boolean(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Set by the feature flag API when the cohort is deleted or does not exist.'
                                                                ),
                                                            cohort_missing: zod
                                                                .union([zod.boolean(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Set by the feature flag API when the cohort does not exist, so it cannot be restored.'
                                                                ),
                                                            cohort_name: zod
                                                                .union([zod.string(), zod.null()])
                                                                .optional(),
                                                            key: zod
                                                                .literal('id')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightKeyDefault
                                                                ),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod
                                                                .union([
                                                                    zod.enum([
                                                                        'exact',
                                                                        'is_not',
                                                                        'icontains',
                                                                        'not_icontains',
                                                                        'starts_with',
                                                                        'not_starts_with',
                                                                        'ends_with',
                                                                        'not_ends_with',
                                                                        'regex',
                                                                        'not_regex',
                                                                        'gt',
                                                                        'gte',
                                                                        'lt',
                                                                        'lte',
                                                                        'is_set',
                                                                        'is_not_set',
                                                                        'is_date_exact',
                                                                        'is_date_before',
                                                                        'is_date_after',
                                                                        'between',
                                                                        'not_between',
                                                                        'min',
                                                                        'max',
                                                                        'in',
                                                                        'not_in',
                                                                        'is_cleaned_path_exact',
                                                                        'is_cleaned_path_not_exact',
                                                                        'flag_evaluates_to',
                                                                        'semver_eq',
                                                                        'semver_neq',
                                                                        'semver_gt',
                                                                        'semver_gte',
                                                                        'semver_lt',
                                                                        'semver_lte',
                                                                        'semver_tilde',
                                                                        'semver_caret',
                                                                        'semver_wildcard',
                                                                        'icontains_multi',
                                                                        'not_icontains_multi',
                                                                    ]),
                                                                    zod.null(),
                                                                ])
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightOperatorDefault
                                                                ),
                                                            type: zod
                                                                .literal('cohort')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightTypeDefault
                                                                ),
                                                            value: zod.number(),
                                                        }),
                                                        zod.object({
                                                            key: zod.union([
                                                                zod.enum([
                                                                    'duration',
                                                                    'active_seconds',
                                                                    'inactive_seconds',
                                                                ]),
                                                                zod.string(),
                                                            ]),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('recording')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemNineTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('log_entry')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnezeroTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            group_key_names: zod
                                                                .union([
                                                                    zod.record(zod.string(), zod.string()),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                            group_type_index: zod
                                                                .union([zod.number(), zod.null()])
                                                                .optional(),
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('group')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneoneTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('feature')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnetwoTypeDefault
                                                                )
                                                                .describe(
                                                                    'Event property with \"$feature\/\" prepended'
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string().describe('The key should be the flag ID'),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod
                                                                .literal('flag_evaluates_to')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeOperatorDefault
                                                                )
                                                                .describe(
                                                                    'Only flag_evaluates_to operator is allowed for flag dependencies'
                                                                ),
                                                            type: zod
                                                                .literal('flag')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeTypeDefault
                                                                )
                                                                .describe('Feature flag dependency'),
                                                            value: zod
                                                                .union([zod.boolean(), zod.string()])
                                                                .describe(
                                                                    'The value can be true, false, or a variant name'
                                                                ),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            type: zod
                                                                .literal('hogql')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefourTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            type: zod
                                                                .literal('empty')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefiveTypeDefault
                                                                ),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('data_warehouse')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesixTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('data_warehouse_person_property')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesevenTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('error_tracking_issue')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneeightTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod.enum([
                                                                'log',
                                                                'log_attribute',
                                                                'log_resource_attribute',
                                                            ]),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('metric_attribute')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwozeroTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod.enum([
                                                                'span',
                                                                'span_attribute',
                                                                'span_resource_attribute',
                                                            ]),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('revenue_analytics')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwotwoTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('account_custom_property')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwothreeTypeDefault
                                                                )
                                                                .describe(
                                                                    'Customer analytics account custom property — the key is the property definition id'
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('workflow_variable')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofourTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            event_filters: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.object({
                                                                                key: zod.string(),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                operator: zod
                                                                                    .union([
                                                                                        zod.enum([
                                                                                            'exact',
                                                                                            'is_not',
                                                                                            'icontains',
                                                                                            'not_icontains',
                                                                                            'starts_with',
                                                                                            'not_starts_with',
                                                                                            'ends_with',
                                                                                            'not_ends_with',
                                                                                            'regex',
                                                                                            'not_regex',
                                                                                            'gt',
                                                                                            'gte',
                                                                                            'lt',
                                                                                            'lte',
                                                                                            'is_set',
                                                                                            'is_not_set',
                                                                                            'is_date_exact',
                                                                                            'is_date_before',
                                                                                            'is_date_after',
                                                                                            'between',
                                                                                            'not_between',
                                                                                            'min',
                                                                                            'max',
                                                                                            'in',
                                                                                            'not_in',
                                                                                            'is_cleaned_path_exact',
                                                                                            'is_cleaned_path_not_exact',
                                                                                            'flag_evaluates_to',
                                                                                            'semver_eq',
                                                                                            'semver_neq',
                                                                                            'semver_gt',
                                                                                            'semver_gte',
                                                                                            'semver_lt',
                                                                                            'semver_lte',
                                                                                            'semver_tilde',
                                                                                            'semver_caret',
                                                                                            'semver_wildcard',
                                                                                            'icontains_multi',
                                                                                            'not_icontains_multi',
                                                                                        ]),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .default(
                                                                                        platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneOperatorDefault
                                                                                    ),
                                                                                type: zod
                                                                                    .literal('event')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneTypeDefault
                                                                                    )
                                                                                    .describe('Event properties'),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                            zod.object({
                                                                                key: zod.string(),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                operator: zod.enum([
                                                                                    'exact',
                                                                                    'is_not',
                                                                                    'icontains',
                                                                                    'not_icontains',
                                                                                    'starts_with',
                                                                                    'not_starts_with',
                                                                                    'ends_with',
                                                                                    'not_ends_with',
                                                                                    'regex',
                                                                                    'not_regex',
                                                                                    'gt',
                                                                                    'gte',
                                                                                    'lt',
                                                                                    'lte',
                                                                                    'is_set',
                                                                                    'is_not_set',
                                                                                    'is_date_exact',
                                                                                    'is_date_before',
                                                                                    'is_date_after',
                                                                                    'between',
                                                                                    'not_between',
                                                                                    'min',
                                                                                    'max',
                                                                                    'in',
                                                                                    'not_in',
                                                                                    'is_cleaned_path_exact',
                                                                                    'is_cleaned_path_not_exact',
                                                                                    'flag_evaluates_to',
                                                                                    'semver_eq',
                                                                                    'semver_neq',
                                                                                    'semver_gt',
                                                                                    'semver_gte',
                                                                                    'semver_lt',
                                                                                    'semver_lte',
                                                                                    'semver_tilde',
                                                                                    'semver_caret',
                                                                                    'semver_wildcard',
                                                                                    'icontains_multi',
                                                                                    'not_icontains_multi',
                                                                                ]),
                                                                                type: zod
                                                                                    .literal('person')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemTwoTypeDefault
                                                                                    )
                                                                                    .describe('Person properties'),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                            zod.object({
                                                                                key: zod.enum([
                                                                                    'tag_name',
                                                                                    'text',
                                                                                    'href',
                                                                                    'selector',
                                                                                ]),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                operator: zod.enum([
                                                                                    'exact',
                                                                                    'is_not',
                                                                                    'icontains',
                                                                                    'not_icontains',
                                                                                    'starts_with',
                                                                                    'not_starts_with',
                                                                                    'ends_with',
                                                                                    'not_ends_with',
                                                                                    'regex',
                                                                                    'not_regex',
                                                                                    'gt',
                                                                                    'gte',
                                                                                    'lt',
                                                                                    'lte',
                                                                                    'is_set',
                                                                                    'is_not_set',
                                                                                    'is_date_exact',
                                                                                    'is_date_before',
                                                                                    'is_date_after',
                                                                                    'between',
                                                                                    'not_between',
                                                                                    'min',
                                                                                    'max',
                                                                                    'in',
                                                                                    'not_in',
                                                                                    'is_cleaned_path_exact',
                                                                                    'is_cleaned_path_not_exact',
                                                                                    'flag_evaluates_to',
                                                                                    'semver_eq',
                                                                                    'semver_neq',
                                                                                    'semver_gt',
                                                                                    'semver_gte',
                                                                                    'semver_lt',
                                                                                    'semver_lte',
                                                                                    'semver_tilde',
                                                                                    'semver_caret',
                                                                                    'semver_wildcard',
                                                                                    'icontains_multi',
                                                                                    'not_icontains_multi',
                                                                                ]),
                                                                                type: zod
                                                                                    .literal('element')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemThreeTypeDefault
                                                                                    ),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                            zod.object({
                                                                                key: zod.string(),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                operator: zod.enum([
                                                                                    'exact',
                                                                                    'is_not',
                                                                                    'icontains',
                                                                                    'not_icontains',
                                                                                    'starts_with',
                                                                                    'not_starts_with',
                                                                                    'ends_with',
                                                                                    'not_ends_with',
                                                                                    'regex',
                                                                                    'not_regex',
                                                                                    'gt',
                                                                                    'gte',
                                                                                    'lt',
                                                                                    'lte',
                                                                                    'is_set',
                                                                                    'is_not_set',
                                                                                    'is_date_exact',
                                                                                    'is_date_before',
                                                                                    'is_date_after',
                                                                                    'between',
                                                                                    'not_between',
                                                                                    'min',
                                                                                    'max',
                                                                                    'in',
                                                                                    'not_in',
                                                                                    'is_cleaned_path_exact',
                                                                                    'is_cleaned_path_not_exact',
                                                                                    'flag_evaluates_to',
                                                                                    'semver_eq',
                                                                                    'semver_neq',
                                                                                    'semver_gt',
                                                                                    'semver_gte',
                                                                                    'semver_lt',
                                                                                    'semver_lte',
                                                                                    'semver_tilde',
                                                                                    'semver_caret',
                                                                                    'semver_wildcard',
                                                                                    'icontains_multi',
                                                                                    'not_icontains_multi',
                                                                                ]),
                                                                                type: zod
                                                                                    .literal('feature')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFourTypeDefault
                                                                                    )
                                                                                    .describe(
                                                                                        'Event property with \"$feature\/\" prepended'
                                                                                    ),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                            zod.object({
                                                                                key: zod.string(),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                type: zod
                                                                                    .literal('hogql')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFiveTypeDefault
                                                                                    ),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                        ])
                                                                    ),
                                                                    zod.null(),
                                                                ])
                                                                .optional()
                                                                .describe(
                                                                    'Extra property filters the matching events must satisfy. Deliberately excludes nested behavioral\/cohort filters and groups'
                                                                ),
                                                            event_type: zod.enum(['events', 'actions']),
                                                            explicit_datetime: zod
                                                                .union([zod.string(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Absolute or relative (e.g. -30d) lower date bound — alternative to time_value\/time_interval'
                                                                ),
                                                            explicit_datetime_to: zod
                                                                .union([zod.string(), zod.null()])
                                                                .optional(),
                                                            key: zod
                                                                .string()
                                                                .describe(
                                                                    "Event name, or action id when event_type is 'actions'"
                                                                ),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            negation: zod
                                                                .union([zod.boolean(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Match persons who did NOT satisfy the criterion. Not the same as a low count — zero-occurrence persons never match count operators'
                                                                ),
                                                            operator: zod
                                                                .union([
                                                                    zod.enum([
                                                                        'exact',
                                                                        'is_not',
                                                                        'icontains',
                                                                        'not_icontains',
                                                                        'starts_with',
                                                                        'not_starts_with',
                                                                        'ends_with',
                                                                        'not_ends_with',
                                                                        'regex',
                                                                        'not_regex',
                                                                        'gt',
                                                                        'gte',
                                                                        'lt',
                                                                        'lte',
                                                                        'is_set',
                                                                        'is_not_set',
                                                                        'is_date_exact',
                                                                        'is_date_before',
                                                                        'is_date_after',
                                                                        'between',
                                                                        'not_between',
                                                                        'min',
                                                                        'max',
                                                                        'in',
                                                                        'not_in',
                                                                        'is_cleaned_path_exact',
                                                                        'is_cleaned_path_not_exact',
                                                                        'flag_evaluates_to',
                                                                        'semver_eq',
                                                                        'semver_neq',
                                                                        'semver_gt',
                                                                        'semver_gte',
                                                                        'semver_lt',
                                                                        'semver_lte',
                                                                        'semver_tilde',
                                                                        'semver_caret',
                                                                        'semver_wildcard',
                                                                        'icontains_multi',
                                                                        'not_icontains_multi',
                                                                    ]),
                                                                    zod.null(),
                                                                ])
                                                                .optional()
                                                                .describe(
                                                                    'Count comparison for performed_event_multiple, defaults to exact'
                                                                ),
                                                            operator_value: zod
                                                                .union([zod.number(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Count threshold for performed_event_multiple'
                                                                ),
                                                            time_interval: zod
                                                                .union([
                                                                    zod.enum(['day', 'week', 'month', 'year']),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                            time_value: zod
                                                                .union([zod.number(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Relative time window size, paired with time_interval'
                                                                ),
                                                            type: zod
                                                                .literal('behavioral')
                                                                .default(
                                                                    platformAlertsCreateBodyThreeSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveTypeDefault
                                                                )
                                                                .describe(
                                                                    "Person performed (or didn't perform) an event in a time window. ClickHouse-only — not evaluable by flags or CDP"
                                                                ),
                                                            value: zod.enum([
                                                                'performed_event',
                                                                'performed_event_multiple',
                                                            ]),
                                                        }),
                                                    ])
                                                ),
                                            })
                                        ),
                                    }),
                                    zod.null(),
                                ])
                                .optional(),
                            serviceNames: zod.union([zod.array(zod.string()), zod.null()]).optional(),
                            severityLevels: zod
                                .union([
                                    zod.array(zod.enum(['trace', 'debug', 'info', 'warn', 'error', 'fatal'])),
                                    zod.null(),
                                ])
                                .optional(),
                        })
                        .describe(
                            'The logs the alert counts: severityLevels, serviceNames, or a filterGroup of property filters. An enabled alert needs at least one.'
                        ),
                    condition: zod
                        .object({
                            threshold_count: zod
                                .number()
                                .min(platformAlertsCreateBodyThreeSourceConfigOneConditionThresholdCountMin)
                                .max(platformAlertsCreateBodyThreeSourceConfigOneConditionThresholdCountMax)
                                .describe(
                                    'Number of matching log entries in the window that breaches the threshold. Use 0 with the above operator to fire on any matching log.'
                                ),
                            threshold_operator: zod
                                .enum(['above', 'below'])
                                .describe('Whether the alert fires when the count is above or below the threshold.'),
                            window_minutes: zod
                                .union([
                                    zod.literal(5),
                                    zod.literal(10),
                                    zod.literal(15),
                                    zod.literal(30),
                                    zod.literal(60),
                                ])
                                .describe('Time window in minutes over which logs are counted.'),
                        })
                        .describe('The bound the count is checked against.'),
                })
                .describe('Settings for a logs alert. The bound the alert is evaluated against is under condition.'),
            grouping: zod
                .object({
                    mode: zod
                        .enum(['single', 'by_result_labels'])
                        .describe('\* `single` - Single\n\* `by_result_labels` - By result labels')
                        .describe(
                            'single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.\n\n\* `single` - Single\n\* `by_result_labels` - By result labels'
                        ),
                    keys: zod
                        .array(zod.string())
                        .optional()
                        .describe(
                            'Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message.'
                        ),
                    max_instances: zod
                        .number()
                        .min(1)
                        .max(platformAlertsCreateBodyThreeGroupingOneMaxInstancesMax)
                        .default(platformAlertsCreateBodyThreeGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsCreateBodyThreeGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances. Defaults to mode single.'),
            schedule_restriction: zod
                .union([
                    zod.object({
                        blocked_windows: zod
                            .array(
                                zod.object({
                                    start: zod
                                        .string()
                                        .describe(
                                            'Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)).'
                                        ),
                                    end: zod
                                        .string()
                                        .describe(
                                            'End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally.'
                                        ),
                                })
                            )
                            .describe(
                                'Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyThreeEvaluationPeriodsMax)
                .default(platformAlertsCreateBodyThreeEvaluationPeriodsDefault)
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyThreeDatapointsToAlarmMax)
                .default(platformAlertsCreateBodyThreeDatapointsToAlarmDefault)
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsCreateBodyThreeCooldownMinutesMin)
                .max(platformAlertsCreateBodyThreeCooldownMinutesMax)
                .default(platformAlertsCreateBodyThreeCooldownMinutesDefault)
                .describe('Minimum minutes between notifications for the same alert. Defaults to 0.'),
            send_resolved: zod
                .boolean()
                .default(platformAlertsCreateBodyThreeSendResolvedDefault)
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true.'
                ),
            labels: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Labels that say who owns the alert and how urgent it is, such as {\"team\": \"checkout\", \"severity\": \"critical\"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.'
                ),
            annotations: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Context for whoever responds, such as {\"runbook_url\": \"https:\/\/...\"}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https:\/\/.'
                ),
        })
        .describe('The settings of a new alert. Every one but source_config has a default, which is stored.'),
    zod
        .object({
            source_kind: zod
                .enum(['metrics'])
                .describe('Product whose data the alert evaluates. It cannot change after the create.'),
            name: zod
                .string()
                .max(platformAlertsCreateBodyFourNameMax)
                .default(platformAlertsCreateBodyFourNameDefault)
                .describe("Human-readable name of the alert. Defaults to 'Untitled alert'."),
            enabled: zod
                .boolean()
                .default(platformAlertsCreateBodyFourEnabledDefault)
                .describe('Whether the alert is evaluated on schedule. Defaults to true.'),
            source_config: zod
                .object({
                    query: zod
                        .string()
                        .min(1)
                        .max(platformAlertsCreateBodyFourSourceConfigOneQueryMax)
                        .describe(
                            "A PromQL expression over this project's metrics. Each series it returns is one group. For a threshold condition, leave the comparison out of the expression."
                        ),
                    condition: zod
                        .object({
                            kind: zod
                                .enum(['threshold', 'present'])
                                .default(platformAlertsCreateBodyFourSourceConfigOneConditionKindDefault)
                                .describe(
                                    "threshold compares each series' latest value with `threshold`. present fires for every series the query returns, for a query that already filters to the series in breach."
                                ),
                            operator: zod
                                .union([zod.enum(['gt', 'gte', 'lt', 'lte', 'eq', 'ne']), zod.null()])
                                .optional()
                                .describe("How a series' value compares with `threshold`. Required for a threshold."),
                            threshold: zod
                                .union([zod.number(), zod.null()])
                                .optional()
                                .describe('The value a series is compared with. Required for a threshold.'),
                        })
                        .describe('When a series is in breach.'),
                })
                .describe('Settings for a metrics alert. The bound the alert is evaluated against is under condition.'),
            grouping: zod
                .object({
                    mode: zod
                        .enum(['single', 'by_result_labels'])
                        .describe('\* `single` - Single\n\* `by_result_labels` - By result labels')
                        .describe(
                            'single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.\n\n\* `single` - Single\n\* `by_result_labels` - By result labels'
                        ),
                    keys: zod
                        .array(zod.string())
                        .optional()
                        .describe(
                            'Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message.'
                        ),
                    max_instances: zod
                        .number()
                        .min(1)
                        .max(platformAlertsCreateBodyFourGroupingOneMaxInstancesMax)
                        .default(platformAlertsCreateBodyFourGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsCreateBodyFourGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances. Defaults to mode single.'),
            schedule_restriction: zod
                .union([
                    zod.object({
                        blocked_windows: zod
                            .array(
                                zod.object({
                                    start: zod
                                        .string()
                                        .describe(
                                            'Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)).'
                                        ),
                                    end: zod
                                        .string()
                                        .describe(
                                            'End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally.'
                                        ),
                                })
                            )
                            .describe(
                                'Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyFourEvaluationPeriodsMax)
                .default(platformAlertsCreateBodyFourEvaluationPeriodsDefault)
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyFourDatapointsToAlarmMax)
                .default(platformAlertsCreateBodyFourDatapointsToAlarmDefault)
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsCreateBodyFourCooldownMinutesMin)
                .max(platformAlertsCreateBodyFourCooldownMinutesMax)
                .default(platformAlertsCreateBodyFourCooldownMinutesDefault)
                .describe('Minimum minutes between notifications for the same alert. Defaults to 0.'),
            send_resolved: zod
                .boolean()
                .default(platformAlertsCreateBodyFourSendResolvedDefault)
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true.'
                ),
            labels: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Labels that say who owns the alert and how urgent it is, such as {\"team\": \"checkout\", \"severity\": \"critical\"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.'
                ),
            annotations: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Context for whoever responds, such as {\"runbook_url\": \"https:\/\/...\"}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https:\/\/.'
                ),
            check_interval_minutes: zod
                .number()
                .min(1)
                .optional()
                .describe(
                    'Minutes between scheduled checks. One of: 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60. Defaults to 1 on a create. An edit that leaves it out keeps the stored value.'
                ),
        })
        .describe('The settings of a new alert. Every one but source_config has a default, which is stored.'),
    zod
        .object({
            source_kind: zod
                .enum(['traces'])
                .describe('Product whose data the alert evaluates. It cannot change after the create.'),
            name: zod
                .string()
                .max(platformAlertsCreateBodyFiveNameMax)
                .default(platformAlertsCreateBodyFiveNameDefault)
                .describe("Human-readable name of the alert. Defaults to 'Untitled alert'."),
            enabled: zod
                .boolean()
                .default(platformAlertsCreateBodyFiveEnabledDefault)
                .describe('Whether the alert is evaluated on schedule. Defaults to true.'),
            source_config: zod
                .object({
                    filters: zod
                        .object({
                            serviceNames: zod
                                .array(zod.string())
                                .optional()
                                .describe('Services whose requests the alert measures.'),
                            filterGroup: zod
                                .union([
                                    zod.object({
                                        type: zod.enum(['AND', 'OR']),
                                        values: zod.array(
                                            zod.object({
                                                type: zod.enum(['AND', 'OR']),
                                                values: zod.array(
                                                    zod.union([
                                                        zod.unknown(),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod
                                                                .union([
                                                                    zod.enum([
                                                                        'exact',
                                                                        'is_not',
                                                                        'icontains',
                                                                        'not_icontains',
                                                                        'starts_with',
                                                                        'not_starts_with',
                                                                        'ends_with',
                                                                        'not_ends_with',
                                                                        'regex',
                                                                        'not_regex',
                                                                        'gt',
                                                                        'gte',
                                                                        'lt',
                                                                        'lte',
                                                                        'is_set',
                                                                        'is_not_set',
                                                                        'is_date_exact',
                                                                        'is_date_before',
                                                                        'is_date_after',
                                                                        'between',
                                                                        'not_between',
                                                                        'min',
                                                                        'max',
                                                                        'in',
                                                                        'not_in',
                                                                        'is_cleaned_path_exact',
                                                                        'is_cleaned_path_not_exact',
                                                                        'flag_evaluates_to',
                                                                        'semver_eq',
                                                                        'semver_neq',
                                                                        'semver_gt',
                                                                        'semver_gte',
                                                                        'semver_lt',
                                                                        'semver_lte',
                                                                        'semver_tilde',
                                                                        'semver_caret',
                                                                        'semver_wildcard',
                                                                        'icontains_multi',
                                                                        'not_icontains_multi',
                                                                    ]),
                                                                    zod.null(),
                                                                ])
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoOperatorDefault
                                                                ),
                                                            type: zod
                                                                .literal('event')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoTypeDefault
                                                                )
                                                                .describe('Event properties'),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('person')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemThreeTypeDefault
                                                                )
                                                                .describe('Person properties'),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('person_metadata')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFourTypeDefault
                                                                )
                                                                .describe(
                                                                    'Top-level columns on the persons table (e.g. created_at), not properties JSON'
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.enum(['tag_name', 'text', 'href', 'selector']),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('element')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFiveTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('event_metadata')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSixTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('session')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSevenTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            cohort_deleted: zod
                                                                .union([zod.boolean(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Set by the feature flag API when the cohort is deleted or does not exist.'
                                                                ),
                                                            cohort_missing: zod
                                                                .union([zod.boolean(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Set by the feature flag API when the cohort does not exist, so it cannot be restored.'
                                                                ),
                                                            cohort_name: zod
                                                                .union([zod.string(), zod.null()])
                                                                .optional(),
                                                            key: zod
                                                                .literal('id')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightKeyDefault
                                                                ),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod
                                                                .union([
                                                                    zod.enum([
                                                                        'exact',
                                                                        'is_not',
                                                                        'icontains',
                                                                        'not_icontains',
                                                                        'starts_with',
                                                                        'not_starts_with',
                                                                        'ends_with',
                                                                        'not_ends_with',
                                                                        'regex',
                                                                        'not_regex',
                                                                        'gt',
                                                                        'gte',
                                                                        'lt',
                                                                        'lte',
                                                                        'is_set',
                                                                        'is_not_set',
                                                                        'is_date_exact',
                                                                        'is_date_before',
                                                                        'is_date_after',
                                                                        'between',
                                                                        'not_between',
                                                                        'min',
                                                                        'max',
                                                                        'in',
                                                                        'not_in',
                                                                        'is_cleaned_path_exact',
                                                                        'is_cleaned_path_not_exact',
                                                                        'flag_evaluates_to',
                                                                        'semver_eq',
                                                                        'semver_neq',
                                                                        'semver_gt',
                                                                        'semver_gte',
                                                                        'semver_lt',
                                                                        'semver_lte',
                                                                        'semver_tilde',
                                                                        'semver_caret',
                                                                        'semver_wildcard',
                                                                        'icontains_multi',
                                                                        'not_icontains_multi',
                                                                    ]),
                                                                    zod.null(),
                                                                ])
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightOperatorDefault
                                                                ),
                                                            type: zod
                                                                .literal('cohort')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightTypeDefault
                                                                ),
                                                            value: zod.number(),
                                                        }),
                                                        zod.object({
                                                            key: zod.union([
                                                                zod.enum([
                                                                    'duration',
                                                                    'active_seconds',
                                                                    'inactive_seconds',
                                                                ]),
                                                                zod.string(),
                                                            ]),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('recording')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemNineTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('log_entry')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnezeroTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            group_key_names: zod
                                                                .union([
                                                                    zod.record(zod.string(), zod.string()),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                            group_type_index: zod
                                                                .union([zod.number(), zod.null()])
                                                                .optional(),
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('group')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneoneTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('feature')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnetwoTypeDefault
                                                                )
                                                                .describe(
                                                                    'Event property with \"$feature\/\" prepended'
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string().describe('The key should be the flag ID'),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod
                                                                .literal('flag_evaluates_to')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeOperatorDefault
                                                                )
                                                                .describe(
                                                                    'Only flag_evaluates_to operator is allowed for flag dependencies'
                                                                ),
                                                            type: zod
                                                                .literal('flag')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeTypeDefault
                                                                )
                                                                .describe('Feature flag dependency'),
                                                            value: zod
                                                                .union([zod.boolean(), zod.string()])
                                                                .describe(
                                                                    'The value can be true, false, or a variant name'
                                                                ),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            type: zod
                                                                .literal('hogql')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefourTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            type: zod
                                                                .literal('empty')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefiveTypeDefault
                                                                ),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('data_warehouse')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesixTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('data_warehouse_person_property')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesevenTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('error_tracking_issue')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneeightTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod.enum([
                                                                'log',
                                                                'log_attribute',
                                                                'log_resource_attribute',
                                                            ]),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('metric_attribute')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwozeroTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod.enum([
                                                                'span',
                                                                'span_attribute',
                                                                'span_resource_attribute',
                                                            ]),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('revenue_analytics')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwotwoTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('account_custom_property')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwothreeTypeDefault
                                                                )
                                                                .describe(
                                                                    'Customer analytics account custom property — the key is the property definition id'
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            key: zod.string(),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            operator: zod.enum([
                                                                'exact',
                                                                'is_not',
                                                                'icontains',
                                                                'not_icontains',
                                                                'starts_with',
                                                                'not_starts_with',
                                                                'ends_with',
                                                                'not_ends_with',
                                                                'regex',
                                                                'not_regex',
                                                                'gt',
                                                                'gte',
                                                                'lt',
                                                                'lte',
                                                                'is_set',
                                                                'is_not_set',
                                                                'is_date_exact',
                                                                'is_date_before',
                                                                'is_date_after',
                                                                'between',
                                                                'not_between',
                                                                'min',
                                                                'max',
                                                                'in',
                                                                'not_in',
                                                                'is_cleaned_path_exact',
                                                                'is_cleaned_path_not_exact',
                                                                'flag_evaluates_to',
                                                                'semver_eq',
                                                                'semver_neq',
                                                                'semver_gt',
                                                                'semver_gte',
                                                                'semver_lt',
                                                                'semver_lte',
                                                                'semver_tilde',
                                                                'semver_caret',
                                                                'semver_wildcard',
                                                                'icontains_multi',
                                                                'not_icontains_multi',
                                                            ]),
                                                            type: zod
                                                                .literal('workflow_variable')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofourTypeDefault
                                                                ),
                                                            value: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.string(),
                                                                            zod.number(),
                                                                            zod.boolean(),
                                                                        ])
                                                                    ),
                                                                    zod.string(),
                                                                    zod.number(),
                                                                    zod.boolean(),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                        }),
                                                        zod.object({
                                                            event_filters: zod
                                                                .union([
                                                                    zod.array(
                                                                        zod.union([
                                                                            zod.object({
                                                                                key: zod.string(),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                operator: zod
                                                                                    .union([
                                                                                        zod.enum([
                                                                                            'exact',
                                                                                            'is_not',
                                                                                            'icontains',
                                                                                            'not_icontains',
                                                                                            'starts_with',
                                                                                            'not_starts_with',
                                                                                            'ends_with',
                                                                                            'not_ends_with',
                                                                                            'regex',
                                                                                            'not_regex',
                                                                                            'gt',
                                                                                            'gte',
                                                                                            'lt',
                                                                                            'lte',
                                                                                            'is_set',
                                                                                            'is_not_set',
                                                                                            'is_date_exact',
                                                                                            'is_date_before',
                                                                                            'is_date_after',
                                                                                            'between',
                                                                                            'not_between',
                                                                                            'min',
                                                                                            'max',
                                                                                            'in',
                                                                                            'not_in',
                                                                                            'is_cleaned_path_exact',
                                                                                            'is_cleaned_path_not_exact',
                                                                                            'flag_evaluates_to',
                                                                                            'semver_eq',
                                                                                            'semver_neq',
                                                                                            'semver_gt',
                                                                                            'semver_gte',
                                                                                            'semver_lt',
                                                                                            'semver_lte',
                                                                                            'semver_tilde',
                                                                                            'semver_caret',
                                                                                            'semver_wildcard',
                                                                                            'icontains_multi',
                                                                                            'not_icontains_multi',
                                                                                        ]),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .default(
                                                                                        platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneOperatorDefault
                                                                                    ),
                                                                                type: zod
                                                                                    .literal('event')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneTypeDefault
                                                                                    )
                                                                                    .describe('Event properties'),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                            zod.object({
                                                                                key: zod.string(),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                operator: zod.enum([
                                                                                    'exact',
                                                                                    'is_not',
                                                                                    'icontains',
                                                                                    'not_icontains',
                                                                                    'starts_with',
                                                                                    'not_starts_with',
                                                                                    'ends_with',
                                                                                    'not_ends_with',
                                                                                    'regex',
                                                                                    'not_regex',
                                                                                    'gt',
                                                                                    'gte',
                                                                                    'lt',
                                                                                    'lte',
                                                                                    'is_set',
                                                                                    'is_not_set',
                                                                                    'is_date_exact',
                                                                                    'is_date_before',
                                                                                    'is_date_after',
                                                                                    'between',
                                                                                    'not_between',
                                                                                    'min',
                                                                                    'max',
                                                                                    'in',
                                                                                    'not_in',
                                                                                    'is_cleaned_path_exact',
                                                                                    'is_cleaned_path_not_exact',
                                                                                    'flag_evaluates_to',
                                                                                    'semver_eq',
                                                                                    'semver_neq',
                                                                                    'semver_gt',
                                                                                    'semver_gte',
                                                                                    'semver_lt',
                                                                                    'semver_lte',
                                                                                    'semver_tilde',
                                                                                    'semver_caret',
                                                                                    'semver_wildcard',
                                                                                    'icontains_multi',
                                                                                    'not_icontains_multi',
                                                                                ]),
                                                                                type: zod
                                                                                    .literal('person')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemTwoTypeDefault
                                                                                    )
                                                                                    .describe('Person properties'),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                            zod.object({
                                                                                key: zod.enum([
                                                                                    'tag_name',
                                                                                    'text',
                                                                                    'href',
                                                                                    'selector',
                                                                                ]),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                operator: zod.enum([
                                                                                    'exact',
                                                                                    'is_not',
                                                                                    'icontains',
                                                                                    'not_icontains',
                                                                                    'starts_with',
                                                                                    'not_starts_with',
                                                                                    'ends_with',
                                                                                    'not_ends_with',
                                                                                    'regex',
                                                                                    'not_regex',
                                                                                    'gt',
                                                                                    'gte',
                                                                                    'lt',
                                                                                    'lte',
                                                                                    'is_set',
                                                                                    'is_not_set',
                                                                                    'is_date_exact',
                                                                                    'is_date_before',
                                                                                    'is_date_after',
                                                                                    'between',
                                                                                    'not_between',
                                                                                    'min',
                                                                                    'max',
                                                                                    'in',
                                                                                    'not_in',
                                                                                    'is_cleaned_path_exact',
                                                                                    'is_cleaned_path_not_exact',
                                                                                    'flag_evaluates_to',
                                                                                    'semver_eq',
                                                                                    'semver_neq',
                                                                                    'semver_gt',
                                                                                    'semver_gte',
                                                                                    'semver_lt',
                                                                                    'semver_lte',
                                                                                    'semver_tilde',
                                                                                    'semver_caret',
                                                                                    'semver_wildcard',
                                                                                    'icontains_multi',
                                                                                    'not_icontains_multi',
                                                                                ]),
                                                                                type: zod
                                                                                    .literal('element')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemThreeTypeDefault
                                                                                    ),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                            zod.object({
                                                                                key: zod.string(),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                operator: zod.enum([
                                                                                    'exact',
                                                                                    'is_not',
                                                                                    'icontains',
                                                                                    'not_icontains',
                                                                                    'starts_with',
                                                                                    'not_starts_with',
                                                                                    'ends_with',
                                                                                    'not_ends_with',
                                                                                    'regex',
                                                                                    'not_regex',
                                                                                    'gt',
                                                                                    'gte',
                                                                                    'lt',
                                                                                    'lte',
                                                                                    'is_set',
                                                                                    'is_not_set',
                                                                                    'is_date_exact',
                                                                                    'is_date_before',
                                                                                    'is_date_after',
                                                                                    'between',
                                                                                    'not_between',
                                                                                    'min',
                                                                                    'max',
                                                                                    'in',
                                                                                    'not_in',
                                                                                    'is_cleaned_path_exact',
                                                                                    'is_cleaned_path_not_exact',
                                                                                    'flag_evaluates_to',
                                                                                    'semver_eq',
                                                                                    'semver_neq',
                                                                                    'semver_gt',
                                                                                    'semver_gte',
                                                                                    'semver_lt',
                                                                                    'semver_lte',
                                                                                    'semver_tilde',
                                                                                    'semver_caret',
                                                                                    'semver_wildcard',
                                                                                    'icontains_multi',
                                                                                    'not_icontains_multi',
                                                                                ]),
                                                                                type: zod
                                                                                    .literal('feature')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFourTypeDefault
                                                                                    )
                                                                                    .describe(
                                                                                        'Event property with \"$feature\/\" prepended'
                                                                                    ),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                            zod.object({
                                                                                key: zod.string(),
                                                                                label: zod
                                                                                    .union([zod.string(), zod.null()])
                                                                                    .optional(),
                                                                                type: zod
                                                                                    .literal('hogql')
                                                                                    .default(
                                                                                        platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFiveTypeDefault
                                                                                    ),
                                                                                value: zod
                                                                                    .union([
                                                                                        zod.array(
                                                                                            zod.union([
                                                                                                zod.string(),
                                                                                                zod.number(),
                                                                                                zod.boolean(),
                                                                                            ])
                                                                                        ),
                                                                                        zod.string(),
                                                                                        zod.number(),
                                                                                        zod.boolean(),
                                                                                        zod.null(),
                                                                                    ])
                                                                                    .optional(),
                                                                            }),
                                                                        ])
                                                                    ),
                                                                    zod.null(),
                                                                ])
                                                                .optional()
                                                                .describe(
                                                                    'Extra property filters the matching events must satisfy. Deliberately excludes nested behavioral\/cohort filters and groups'
                                                                ),
                                                            event_type: zod.enum(['events', 'actions']),
                                                            explicit_datetime: zod
                                                                .union([zod.string(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Absolute or relative (e.g. -30d) lower date bound — alternative to time_value\/time_interval'
                                                                ),
                                                            explicit_datetime_to: zod
                                                                .union([zod.string(), zod.null()])
                                                                .optional(),
                                                            key: zod
                                                                .string()
                                                                .describe(
                                                                    "Event name, or action id when event_type is 'actions'"
                                                                ),
                                                            label: zod.union([zod.string(), zod.null()]).optional(),
                                                            negation: zod
                                                                .union([zod.boolean(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Match persons who did NOT satisfy the criterion. Not the same as a low count — zero-occurrence persons never match count operators'
                                                                ),
                                                            operator: zod
                                                                .union([
                                                                    zod.enum([
                                                                        'exact',
                                                                        'is_not',
                                                                        'icontains',
                                                                        'not_icontains',
                                                                        'starts_with',
                                                                        'not_starts_with',
                                                                        'ends_with',
                                                                        'not_ends_with',
                                                                        'regex',
                                                                        'not_regex',
                                                                        'gt',
                                                                        'gte',
                                                                        'lt',
                                                                        'lte',
                                                                        'is_set',
                                                                        'is_not_set',
                                                                        'is_date_exact',
                                                                        'is_date_before',
                                                                        'is_date_after',
                                                                        'between',
                                                                        'not_between',
                                                                        'min',
                                                                        'max',
                                                                        'in',
                                                                        'not_in',
                                                                        'is_cleaned_path_exact',
                                                                        'is_cleaned_path_not_exact',
                                                                        'flag_evaluates_to',
                                                                        'semver_eq',
                                                                        'semver_neq',
                                                                        'semver_gt',
                                                                        'semver_gte',
                                                                        'semver_lt',
                                                                        'semver_lte',
                                                                        'semver_tilde',
                                                                        'semver_caret',
                                                                        'semver_wildcard',
                                                                        'icontains_multi',
                                                                        'not_icontains_multi',
                                                                    ]),
                                                                    zod.null(),
                                                                ])
                                                                .optional()
                                                                .describe(
                                                                    'Count comparison for performed_event_multiple, defaults to exact'
                                                                ),
                                                            operator_value: zod
                                                                .union([zod.number(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Count threshold for performed_event_multiple'
                                                                ),
                                                            time_interval: zod
                                                                .union([
                                                                    zod.enum(['day', 'week', 'month', 'year']),
                                                                    zod.null(),
                                                                ])
                                                                .optional(),
                                                            time_value: zod
                                                                .union([zod.number(), zod.null()])
                                                                .optional()
                                                                .describe(
                                                                    'Relative time window size, paired with time_interval'
                                                                ),
                                                            type: zod
                                                                .literal('behavioral')
                                                                .default(
                                                                    platformAlertsCreateBodyFiveSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveTypeDefault
                                                                )
                                                                .describe(
                                                                    "Person performed (or didn't perform) an event in a time window. ClickHouse-only — not evaluable by flags or CDP"
                                                                ),
                                                            value: zod.enum([
                                                                'performed_event',
                                                                'performed_event_multiple',
                                                            ]),
                                                        }),
                                                    ])
                                                ),
                                            })
                                        ),
                                    }),
                                    zod.null(),
                                ])
                                .optional()
                                .describe(
                                    'Span, span attribute and resource attribute filters, as the tracing scene sends.'
                                ),
                        })
                        .optional()
                        .describe('The requests the alert measures.'),
                    condition: zod
                        .object({
                            measure: zod
                                .enum(['request_count', 'error_count', 'error_rate', 'latency'])
                                .describe(
                                    'What the alert measures over requests: their count, the count with an error status, the share with an error status, or a latency percentile. A request is a trace root, server or consumer span.'
                                ),
                            percentile: zod
                                .union([
                                    zod.union([zod.literal(50), zod.literal(90), zod.literal(95), zod.literal(99)]),
                                    zod.null(),
                                ])
                                .optional()
                                .describe('The latency percentile. Required for latency.'),
                            threshold: zod
                                .number()
                                .min(platformAlertsCreateBodyFiveSourceConfigOneConditionThresholdMin)
                                .describe(
                                    'The bound: a count for request_count and error_count, a fraction from 0 to 1 for error_rate, milliseconds for latency.'
                                ),
                            threshold_operator: zod
                                .enum(['above', 'below'])
                                .describe('Whether the alert fires above or below it.'),
                            window_minutes: zod
                                .union([
                                    zod.literal(5),
                                    zod.literal(10),
                                    zod.literal(15),
                                    zod.literal(30),
                                    zod.literal(60),
                                ])
                                .describe('Time window in minutes that each check measures.'),
                        })
                        .describe('The bound the measure is checked against.'),
                })
                .describe('Settings for a traces alert. The bound the alert is evaluated against is under condition.'),
            grouping: zod
                .object({
                    mode: zod
                        .enum(['single', 'by_result_labels'])
                        .describe('\* `single` - Single\n\* `by_result_labels` - By result labels')
                        .describe(
                            'single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.\n\n\* `single` - Single\n\* `by_result_labels` - By result labels'
                        ),
                    keys: zod
                        .array(zod.string())
                        .optional()
                        .describe(
                            'Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message.'
                        ),
                    max_instances: zod
                        .number()
                        .min(1)
                        .max(platformAlertsCreateBodyFiveGroupingOneMaxInstancesMax)
                        .default(platformAlertsCreateBodyFiveGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsCreateBodyFiveGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances. Defaults to mode single.'),
            schedule_restriction: zod
                .union([
                    zod.object({
                        blocked_windows: zod
                            .array(
                                zod.object({
                                    start: zod
                                        .string()
                                        .describe(
                                            'Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)).'
                                        ),
                                    end: zod
                                        .string()
                                        .describe(
                                            'End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally.'
                                        ),
                                })
                            )
                            .describe(
                                'Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyFiveEvaluationPeriodsMax)
                .default(platformAlertsCreateBodyFiveEvaluationPeriodsDefault)
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodyFiveDatapointsToAlarmMax)
                .default(platformAlertsCreateBodyFiveDatapointsToAlarmDefault)
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsCreateBodyFiveCooldownMinutesMin)
                .max(platformAlertsCreateBodyFiveCooldownMinutesMax)
                .default(platformAlertsCreateBodyFiveCooldownMinutesDefault)
                .describe('Minimum minutes between notifications for the same alert. Defaults to 0.'),
            send_resolved: zod
                .boolean()
                .default(platformAlertsCreateBodyFiveSendResolvedDefault)
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true.'
                ),
            labels: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Labels that say who owns the alert and how urgent it is, such as {\"team\": \"checkout\", \"severity\": \"critical\"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.'
                ),
            annotations: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Context for whoever responds, such as {\"runbook_url\": \"https:\/\/...\"}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https:\/\/.'
                ),
        })
        .describe('The settings of a new alert. Every one but source_config has a default, which is stored.'),
    zod
        .object({
            source_kind: zod
                .enum(['warehouse_destination'])
                .describe('Product whose data the alert evaluates. It cannot change after the create.'),
            name: zod
                .string()
                .max(platformAlertsCreateBodySixNameMax)
                .default(platformAlertsCreateBodySixNameDefault)
                .describe("Human-readable name of the alert. Defaults to 'Untitled alert'."),
            enabled: zod
                .boolean()
                .default(platformAlertsCreateBodySixEnabledDefault)
                .describe('Whether the alert is evaluated on schedule. Defaults to true.'),
            source_config: zod
                .object({
                    destination_ids: zod
                        .array(zod.string())
                        .max(platformAlertsCreateBodySixSourceConfigOneDestinationIdsMax)
                        .optional()
                        .describe(
                            'Warehouse destinations the alert watches. Empty watches every destination in the project, including destinations added later. The grouping must be by_result_labels with keys [destination_id].'
                        ),
                    email_project_members: zod
                        .boolean()
                        .default(platformAlertsCreateBodySixSourceConfigOneEmailProjectMembersDefault)
                        .describe(
                            'Whether project members who get data pipeline error emails also get an email when this alert fires or resolves.'
                        ),
                })
                .describe(
                    'Settings for a warehouse_destination alert. The bound the alert is evaluated against is under condition.'
                ),
            grouping: zod
                .object({
                    mode: zod
                        .enum(['single', 'by_result_labels'])
                        .describe('\* `single` - Single\n\* `by_result_labels` - By result labels')
                        .describe(
                            'single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.\n\n\* `single` - Single\n\* `by_result_labels` - By result labels'
                        ),
                    keys: zod
                        .array(zod.string())
                        .optional()
                        .describe(
                            'Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message.'
                        ),
                    max_instances: zod
                        .number()
                        .min(1)
                        .max(platformAlertsCreateBodySixGroupingOneMaxInstancesMax)
                        .default(platformAlertsCreateBodySixGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsCreateBodySixGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances. Defaults to mode single.'),
            schedule_restriction: zod
                .union([
                    zod.object({
                        blocked_windows: zod
                            .array(
                                zod.object({
                                    start: zod
                                        .string()
                                        .describe(
                                            'Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)).'
                                        ),
                                    end: zod
                                        .string()
                                        .describe(
                                            'End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally.'
                                        ),
                                })
                            )
                            .describe(
                                'Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodySixEvaluationPeriodsMax)
                .default(platformAlertsCreateBodySixEvaluationPeriodsDefault)
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodySixDatapointsToAlarmMax)
                .default(platformAlertsCreateBodySixDatapointsToAlarmDefault)
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsCreateBodySixCooldownMinutesMin)
                .max(platformAlertsCreateBodySixCooldownMinutesMax)
                .default(platformAlertsCreateBodySixCooldownMinutesDefault)
                .describe('Minimum minutes between notifications for the same alert. Defaults to 0.'),
            send_resolved: zod
                .boolean()
                .default(platformAlertsCreateBodySixSendResolvedDefault)
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true.'
                ),
            labels: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Labels that say who owns the alert and how urgent it is, such as {\"team\": \"checkout\", \"severity\": \"critical\"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.'
                ),
            annotations: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Context for whoever responds, such as {\"runbook_url\": \"https:\/\/...\"}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https:\/\/.'
                ),
        })
        .describe('The settings of a new alert. Every one but source_config has a default, which is stored.'),
    zod
        .object({
            source_kind: zod
                .enum(['warehouse_source'])
                .describe('Product whose data the alert evaluates. It cannot change after the create.'),
            name: zod
                .string()
                .max(platformAlertsCreateBodySevenNameMax)
                .default(platformAlertsCreateBodySevenNameDefault)
                .describe("Human-readable name of the alert. Defaults to 'Untitled alert'."),
            enabled: zod
                .boolean()
                .default(platformAlertsCreateBodySevenEnabledDefault)
                .describe('Whether the alert is evaluated on schedule. Defaults to true.'),
            source_config: zod
                .object({
                    source_ids: zod
                        .array(zod.string())
                        .max(platformAlertsCreateBodySevenSourceConfigOneSourceIdsMax)
                        .optional()
                        .describe(
                            'Warehouse sources the alert watches. Empty watches every source in the project, including sources added later.'
                        ),
                    group_by: zod
                        .enum(['schema', 'source'])
                        .default(platformAlertsCreateBodySevenSourceConfigOneGroupByDefault)
                        .describe(
                            'schema keeps one alert instance, and sends one message, per failing table. source keeps one per source, whatever number of its tables fail. The grouping must be by_result_labels with keys [schema_id] or [source_id] to match.'
                        ),
                    include_billing_limits: zod
                        .boolean()
                        .default(platformAlertsCreateBodySevenSourceConfigOneIncludeBillingLimitsDefault)
                        .describe(
                            "Whether a table that stops syncing at the project's billing limit also fires the alert."
                        ),
                    email_project_members: zod
                        .boolean()
                        .default(platformAlertsCreateBodySevenSourceConfigOneEmailProjectMembersDefault)
                        .describe(
                            'Whether project members who get data pipeline error emails also get an email when this alert fires or resolves.'
                        ),
                })
                .describe(
                    'Settings for a warehouse_source alert. The bound the alert is evaluated against is under condition.'
                ),
            grouping: zod
                .object({
                    mode: zod
                        .enum(['single', 'by_result_labels'])
                        .describe('\* `single` - Single\n\* `by_result_labels` - By result labels')
                        .describe(
                            'single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.\n\n\* `single` - Single\n\* `by_result_labels` - By result labels'
                        ),
                    keys: zod
                        .array(zod.string())
                        .optional()
                        .describe(
                            'Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message.'
                        ),
                    max_instances: zod
                        .number()
                        .min(1)
                        .max(platformAlertsCreateBodySevenGroupingOneMaxInstancesMax)
                        .default(platformAlertsCreateBodySevenGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsCreateBodySevenGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances. Defaults to mode single.'),
            schedule_restriction: zod
                .union([
                    zod.object({
                        blocked_windows: zod
                            .array(
                                zod.object({
                                    start: zod
                                        .string()
                                        .describe(
                                            'Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)).'
                                        ),
                                    end: zod
                                        .string()
                                        .describe(
                                            'End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally.'
                                        ),
                                })
                            )
                            .describe(
                                'Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours. Defaults to null.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodySevenEvaluationPeriodsMax)
                .default(platformAlertsCreateBodySevenEvaluationPeriodsDefault)
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441. Defaults to 1.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsCreateBodySevenDatapointsToAlarmMax)
                .default(platformAlertsCreateBodySevenDatapointsToAlarmDefault)
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods. Defaults to 1.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsCreateBodySevenCooldownMinutesMin)
                .max(platformAlertsCreateBodySevenCooldownMinutesMax)
                .default(platformAlertsCreateBodySevenCooldownMinutesDefault)
                .describe('Minimum minutes between notifications for the same alert. Defaults to 0.'),
            send_resolved: zod
                .boolean()
                .default(platformAlertsCreateBodySevenSendResolvedDefault)
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close. Defaults to true.'
                ),
            labels: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Labels that say who owns the alert and how urgent it is, such as {\"team\": \"checkout\", \"severity\": \"critical\"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates.'
                ),
            annotations: zod
                .record(zod.string(), zod.string())
                .optional()
                .describe(
                    'Context for whoever responds, such as {\"runbook_url\": \"https:\/\/...\"}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https:\/\/.'
                ),
        })
        .describe('The settings of a new alert. Every one but source_config has a default, which is stored.'),
])

/**
 * Add a notification destination to an alert. It hears the transitions in `event_kinds`. A PagerDuty destination opens an incident when the alert fires and resolves it when the alert resolves.
 */
export const PlatformAlertsDestinationsCreateParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const platformAlertsDestinationsCreateBodyPagerdutySeverityDefault = `critical`
export const platformAlertsDestinationsCreateBodyPagerdutyRegionDefault = `us`

export const PlatformAlertsDestinationsCreateBody = () => zod.object({
    type: zod
        .enum(['slack', 'webhook', 'teams', 'discord', 'pagerduty'])
        .describe(
            '\* `slack` - Slack\n\* `webhook` - Webhook\n\* `teams` - Microsoft Teams\n\* `discord` - Discord\n\* `pagerduty` - PagerDuty'
        )
        .describe(
            'Notification destination type.\n\n\* `slack` - Slack\n\* `webhook` - Webhook\n\* `teams` - Microsoft Teams\n\* `discord` - Discord\n\* `pagerduty` - PagerDuty'
        ),
    slack_workspace_id: zod
        .number()
        .optional()
        .describe('Integration ID for the Slack workspace. Required when type=slack.'),
    slack_channel_id: zod.string().optional().describe('Slack channel ID. Required when type=slack.'),
    slack_channel_name: zod.string().optional().describe('Human-readable channel name for display.'),
    webhook_url: zod.url().optional().describe('HTTPS endpoint to post to. Required for webhook, teams and discord.'),
    pagerduty_routing_key: zod
        .string()
        .optional()
        .describe('Integration key of a PagerDuty Events API v2 integration. Required when type=pagerduty.'),
    pagerduty_severity: zod
        .enum(['critical', 'error', 'warning', 'info'])
        .describe('\* `critical` - critical\n\* `error` - error\n\* `warning` - warning\n\* `info` - info')
        .default(platformAlertsDestinationsCreateBodyPagerdutySeverityDefault)
        .describe(
            'Severity PagerDuty records on the incident. Used when type=pagerduty.\n\n\* `critical` - critical\n\* `error` - error\n\* `warning` - warning\n\* `info` - info'
        ),
    pagerduty_region: zod
        .enum(['us', 'eu'])
        .describe('\* `us` - us\n\* `eu` - eu')
        .default(platformAlertsDestinationsCreateBodyPagerdutyRegionDefault)
        .describe('PagerDuty service region of the account. Used when type=pagerduty.\n\n\* `us` - us\n\* `eu` - eu'),
    event_kinds: zod
        .array(
            zod
                .enum(['firing', 'resolved', 'errored', 'broken'])
                .describe(
                    '\* `firing` - firing\n\* `resolved` - resolved\n\* `errored` - errored\n\* `broken` - broken'
                )
        )
        .min(1)
        .optional()
        .describe(
            "The alert transitions to send about. Defaults to every kind, or to firing and resolved for PagerDuty, which then hears each incident's trigger and resolve."
        ),
})
