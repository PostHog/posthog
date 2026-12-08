/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 8 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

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

export const platformAlertsCreateBodyOneSourceConfigOneTagsItemMax = 255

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
                        .array(zod.string().min(1).max(platformAlertsCreateBodyOneSourceConfigOneTagsItemMax))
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
 * Get one alert with the runtime state of each of its groups.
 * @summary Get an alert
 */
export const PlatformAlertsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Change some settings of an alert the platform owns. Settings left out keep their stored value. A source_kind that is sent must match the stored value.
 * @summary Change an alert
 */
export const PlatformAlertsPartialUpdateParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const platformAlertsPartialUpdateBodyOneNameMax = 255

export const platformAlertsPartialUpdateBodyOneSourceConfigOneCheckIdsMax = 100

export const platformAlertsPartialUpdateBodyOneSourceConfigOneTagsItemMax = 255

export const platformAlertsPartialUpdateBodyOneSourceConfigOneTagsMax = 50

export const platformAlertsPartialUpdateBodyOneSourceConfigOneMinSeverityDefault = `error`
export const platformAlertsPartialUpdateBodyOneGroupingOneMaxInstancesDefault = 100
export const platformAlertsPartialUpdateBodyOneGroupingOneMaxInstancesMax = 100

export const platformAlertsPartialUpdateBodyOneGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsPartialUpdateBodyOneEvaluationPeriodsMax = 1441

export const platformAlertsPartialUpdateBodyOneDatapointsToAlarmMax = 1441

export const platformAlertsPartialUpdateBodyOneCooldownMinutesMin = 0
export const platformAlertsPartialUpdateBodyOneCooldownMinutesMax = 2147483647

export const platformAlertsPartialUpdateBodyTwoNameMax = 255

export const platformAlertsPartialUpdateBodyTwoSourceConfigOneFiltersPropertiesMax = 20

export const platformAlertsPartialUpdateBodyTwoGroupingOneMaxInstancesDefault = 100
export const platformAlertsPartialUpdateBodyTwoGroupingOneMaxInstancesMax = 100

export const platformAlertsPartialUpdateBodyTwoGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsPartialUpdateBodyTwoEvaluationPeriodsMax = 1441

export const platformAlertsPartialUpdateBodyTwoDatapointsToAlarmMax = 1441

export const platformAlertsPartialUpdateBodyTwoCooldownMinutesMin = 0
export const platformAlertsPartialUpdateBodyTwoCooldownMinutesMax = 2147483647

export const platformAlertsPartialUpdateBodyThreeNameMax = 255

export const platformAlertsPartialUpdateBodyThreeSourceConfigOneConditionThresholdNameDefault = ``
export const platformAlertsPartialUpdateBodyThreeSourceConfigOneConditionThresholdNameMax = 255

export const platformAlertsPartialUpdateBodyThreeSourceConfigOneSkipWeekendDefault = false
export const platformAlertsPartialUpdateBodyThreeSourceConfigOneEvaluationDelayIntervalsDefault = 0
export const platformAlertsPartialUpdateBodyThreeSourceConfigOneEvaluationDelayIntervalsMin = 0

export const platformAlertsPartialUpdateBodyThreeSourceConfigOneInvestigationAgentEnabledDefault = false
export const platformAlertsPartialUpdateBodyThreeSourceConfigOneInvestigationGatesNotificationsDefault = false
export const platformAlertsPartialUpdateBodyThreeSourceConfigOneInvestigationInconclusiveActionDefault = `notify`
export const platformAlertsPartialUpdateBodyThreeGroupingOneMaxInstancesDefault = 100
export const platformAlertsPartialUpdateBodyThreeGroupingOneMaxInstancesMax = 100

export const platformAlertsPartialUpdateBodyThreeGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsPartialUpdateBodyThreeEvaluationPeriodsMax = 1441

export const platformAlertsPartialUpdateBodyThreeDatapointsToAlarmMax = 1441

export const platformAlertsPartialUpdateBodyThreeCooldownMinutesMin = 0
export const platformAlertsPartialUpdateBodyThreeCooldownMinutesMax = 2147483647

export const platformAlertsPartialUpdateBodyFourNameMax = 255

export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoOperatorDefault = `exact`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoTypeDefault = `event`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemThreeTypeDefault = `person`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFourTypeDefault = `person_metadata`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFiveTypeDefault = `element`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSixTypeDefault = `event_metadata`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSevenTypeDefault = `session`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightKeyDefault = `id`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightOperatorDefault = `in`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightTypeDefault = `cohort`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemNineTypeDefault = `recording`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnezeroTypeDefault = `log_entry`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneoneTypeDefault = `group`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnetwoTypeDefault = `feature`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeOperatorDefault = `flag_evaluates_to`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeTypeDefault = `flag`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefourTypeDefault = `hogql`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefiveTypeDefault = `empty`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesixTypeDefault = `data_warehouse`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesevenTypeDefault = `data_warehouse_person_property`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneeightTypeDefault = `error_tracking_issue`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwozeroTypeDefault = `metric_attribute`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwotwoTypeDefault = `revenue_analytics`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwothreeTypeDefault = `account_custom_property`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofourTypeDefault = `workflow_variable`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneOperatorDefault = `exact`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneTypeDefault = `event`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemTwoTypeDefault = `person`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemThreeTypeDefault = `element`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFourTypeDefault = `feature`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFiveTypeDefault = `hogql`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveTypeDefault = `behavioral`
export const platformAlertsPartialUpdateBodyFourSourceConfigOneConditionThresholdCountMin = 0
export const platformAlertsPartialUpdateBodyFourSourceConfigOneConditionThresholdCountMax = 2147483647

export const platformAlertsPartialUpdateBodyFourGroupingOneMaxInstancesDefault = 100
export const platformAlertsPartialUpdateBodyFourGroupingOneMaxInstancesMax = 100

export const platformAlertsPartialUpdateBodyFourGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsPartialUpdateBodyFourEvaluationPeriodsMax = 1441

export const platformAlertsPartialUpdateBodyFourDatapointsToAlarmMax = 1441

export const platformAlertsPartialUpdateBodyFourCooldownMinutesMin = 0
export const platformAlertsPartialUpdateBodyFourCooldownMinutesMax = 2147483647

export const platformAlertsPartialUpdateBodyFiveNameMax = 255

export const platformAlertsPartialUpdateBodyFiveSourceConfigOneQueryMax = 10000

export const platformAlertsPartialUpdateBodyFiveSourceConfigOneConditionKindDefault = `threshold`
export const platformAlertsPartialUpdateBodyFiveGroupingOneMaxInstancesDefault = 100
export const platformAlertsPartialUpdateBodyFiveGroupingOneMaxInstancesMax = 100

export const platformAlertsPartialUpdateBodyFiveGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsPartialUpdateBodyFiveEvaluationPeriodsMax = 1441

export const platformAlertsPartialUpdateBodyFiveDatapointsToAlarmMax = 1441

export const platformAlertsPartialUpdateBodyFiveCooldownMinutesMin = 0
export const platformAlertsPartialUpdateBodyFiveCooldownMinutesMax = 2147483647

export const platformAlertsPartialUpdateBodySixNameMax = 255

export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoOperatorDefault = `exact`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoTypeDefault = `event`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemThreeTypeDefault = `person`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFourTypeDefault = `person_metadata`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFiveTypeDefault = `element`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSixTypeDefault = `event_metadata`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSevenTypeDefault = `session`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightKeyDefault = `id`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightOperatorDefault = `in`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightTypeDefault = `cohort`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemNineTypeDefault = `recording`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnezeroTypeDefault = `log_entry`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneoneTypeDefault = `group`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnetwoTypeDefault = `feature`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeOperatorDefault = `flag_evaluates_to`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeTypeDefault = `flag`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefourTypeDefault = `hogql`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefiveTypeDefault = `empty`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesixTypeDefault = `data_warehouse`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesevenTypeDefault = `data_warehouse_person_property`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneeightTypeDefault = `error_tracking_issue`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwozeroTypeDefault = `metric_attribute`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwotwoTypeDefault = `revenue_analytics`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwothreeTypeDefault = `account_custom_property`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofourTypeDefault = `workflow_variable`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneOperatorDefault = `exact`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneTypeDefault = `event`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemTwoTypeDefault = `person`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemThreeTypeDefault = `element`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFourTypeDefault = `feature`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFiveTypeDefault = `hogql`
export const platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveTypeDefault = `behavioral`
export const platformAlertsPartialUpdateBodySixSourceConfigOneConditionThresholdMin = 0

export const platformAlertsPartialUpdateBodySixGroupingOneMaxInstancesDefault = 100
export const platformAlertsPartialUpdateBodySixGroupingOneMaxInstancesMax = 100

export const platformAlertsPartialUpdateBodySixGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsPartialUpdateBodySixEvaluationPeriodsMax = 1441

export const platformAlertsPartialUpdateBodySixDatapointsToAlarmMax = 1441

export const platformAlertsPartialUpdateBodySixCooldownMinutesMin = 0
export const platformAlertsPartialUpdateBodySixCooldownMinutesMax = 2147483647

export const platformAlertsPartialUpdateBodySevenNameMax = 255

export const platformAlertsPartialUpdateBodySevenSourceConfigOneDestinationIdsMax = 100

export const platformAlertsPartialUpdateBodySevenSourceConfigOneEmailProjectMembersDefault = false
export const platformAlertsPartialUpdateBodySevenGroupingOneMaxInstancesDefault = 100
export const platformAlertsPartialUpdateBodySevenGroupingOneMaxInstancesMax = 100

export const platformAlertsPartialUpdateBodySevenGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsPartialUpdateBodySevenEvaluationPeriodsMax = 1441

export const platformAlertsPartialUpdateBodySevenDatapointsToAlarmMax = 1441

export const platformAlertsPartialUpdateBodySevenCooldownMinutesMin = 0
export const platformAlertsPartialUpdateBodySevenCooldownMinutesMax = 2147483647

export const platformAlertsPartialUpdateBodyEightNameMax = 255

export const platformAlertsPartialUpdateBodyEightSourceConfigOneSourceIdsMax = 100

export const platformAlertsPartialUpdateBodyEightSourceConfigOneGroupByDefault = `source`
export const platformAlertsPartialUpdateBodyEightSourceConfigOneIncludeBillingLimitsDefault = false
export const platformAlertsPartialUpdateBodyEightSourceConfigOneEmailProjectMembersDefault = false
export const platformAlertsPartialUpdateBodyEightGroupingOneMaxInstancesDefault = 100
export const platformAlertsPartialUpdateBodyEightGroupingOneMaxInstancesMax = 100

export const platformAlertsPartialUpdateBodyEightGroupingOneOnOverflowDefault = `degrade_visible`
export const platformAlertsPartialUpdateBodyEightEvaluationPeriodsMax = 1441

export const platformAlertsPartialUpdateBodyEightDatapointsToAlarmMax = 1441

export const platformAlertsPartialUpdateBodyEightCooldownMinutesMin = 0
export const platformAlertsPartialUpdateBodyEightCooldownMinutesMax = 2147483647

export const PlatformAlertsPartialUpdateBody = () => zod.union([
    zod
        .object({
            source_kind: zod
                .enum(['data_quality'])
                .describe(
                    'Product whose data the alert evaluates. It cannot change, so it must match the stored value.'
                ),
            name: zod
                .string()
                .max(platformAlertsPartialUpdateBodyOneNameMax)
                .optional()
                .describe('Human-readable name of the alert.'),
            enabled: zod.boolean().optional().describe('Whether the alert is evaluated on schedule.'),
            source_config: zod
                .object({
                    check_ids: zod
                        .array(zod.string())
                        .max(platformAlertsPartialUpdateBodyOneSourceConfigOneCheckIdsMax)
                        .optional()
                        .describe(
                            'Checks the alert watches. With tags, a check matches when it is listed here or carries one of the tags. Both empty watches every check in the project, including checks added later. The grouping must be by_result_labels with keys [check_id].'
                        ),
                    tags: zod
                        .array(zod.string().min(1).max(platformAlertsPartialUpdateBodyOneSourceConfigOneTagsItemMax))
                        .max(platformAlertsPartialUpdateBodyOneSourceConfigOneTagsMax)
                        .optional()
                        .describe('Watches every check that carries one of these tags. Matching ignores case.'),
                    min_severity: zod
                        .enum(['error', 'warn'])
                        .default(platformAlertsPartialUpdateBodyOneSourceConfigOneMinSeverityDefault)
                        .describe(
                            'error alerts only on error-severity checks. warn also alerts on warn-severity checks.'
                        ),
                })
                .optional()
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
                        .max(platformAlertsPartialUpdateBodyOneGroupingOneMaxInstancesMax)
                        .default(platformAlertsPartialUpdateBodyOneGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsPartialUpdateBodyOneGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances.'),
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
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyOneEvaluationPeriodsMax)
                .optional()
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyOneDatapointsToAlarmMax)
                .optional()
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsPartialUpdateBodyOneCooldownMinutesMin)
                .max(platformAlertsPartialUpdateBodyOneCooldownMinutesMax)
                .optional()
                .describe('Minimum minutes between notifications for the same alert.'),
            send_resolved: zod
                .boolean()
                .optional()
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close.'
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
        .describe('The settings an edit can change. Each source kind subclasses it with a typed `source_config`.'),
    zod
        .object({
            source_kind: zod
                .enum(['error_tracking'])
                .describe(
                    'Product whose data the alert evaluates. It cannot change, so it must match the stored value.'
                ),
            name: zod
                .string()
                .max(platformAlertsPartialUpdateBodyTwoNameMax)
                .optional()
                .describe('Human-readable name of the alert.'),
            enabled: zod.boolean().optional().describe('Whether the alert is evaluated on schedule.'),
            source_config: zod
                .object({
                    filters: zod
                        .object({
                            properties: zod
                                .array(zod.record(zod.string(), zod.unknown()))
                                .max(platformAlertsPartialUpdateBodyTwoSourceConfigOneFiltersPropertiesMax)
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
                .optional()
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
                        .max(platformAlertsPartialUpdateBodyTwoGroupingOneMaxInstancesMax)
                        .default(platformAlertsPartialUpdateBodyTwoGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsPartialUpdateBodyTwoGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances.'),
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
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyTwoEvaluationPeriodsMax)
                .optional()
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyTwoDatapointsToAlarmMax)
                .optional()
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsPartialUpdateBodyTwoCooldownMinutesMin)
                .max(platformAlertsPartialUpdateBodyTwoCooldownMinutesMax)
                .optional()
                .describe('Minimum minutes between notifications for the same alert.'),
            send_resolved: zod
                .boolean()
                .optional()
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close.'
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
        .describe('The settings an edit can change. Each source kind subclasses it with a typed `source_config`.'),
    zod
        .object({
            source_kind: zod
                .enum(['insight'])
                .describe(
                    'Product whose data the alert evaluates. It cannot change, so it must match the stored value.'
                ),
            name: zod
                .string()
                .max(platformAlertsPartialUpdateBodyThreeNameMax)
                .optional()
                .describe('Human-readable name of the alert.'),
            enabled: zod.boolean().optional().describe('Whether the alert is evaluated on schedule.'),
            source_config: zod
                .object({
                    insight_id: zod
                        .number()
                        .describe('The insight the alert checks. It cannot change through this API.'),
                    condition: zod
                        .object({
                            threshold: zod
                                .union([
                                    zod.object({
                                        bounds: zod
                                            .union([
                                                zod.object({
                                                    lower: zod
                                                        .union([zod.number(), zod.null()])
                                                        .optional()
                                                        .describe(
                                                            'Alert fires when the value drops below this number.'
                                                        ),
                                                    upper: zod
                                                        .union([zod.number(), zod.null()])
                                                        .optional()
                                                        .describe('Alert fires when the value exceeds this number.'),
                                                }),
                                                zod.null(),
                                            ])
                                            .optional(),
                                        type: zod
                                            .enum(['absolute', 'percentage'])
                                            .describe(
                                                'Whether bounds are compared as absolute values or as percentage change from the previous interval.'
                                            ),
                                    }),
                                    zod.null(),
                                ])
                                .describe(
                                    "The bounds the insight's value is checked against, absolute or as a percentage change."
                                ),
                            comparison: zod
                                .object({
                                    type: zod.enum(['absolute_value', 'relative_increase', 'relative_decrease']),
                                })
                                .describe(
                                    'How the value is compared: as it is, or as an increase or decrease from the previous interval.'
                                ),
                            threshold_name: zod
                                .string()
                                .max(platformAlertsPartialUpdateBodyThreeSourceConfigOneConditionThresholdNameMax)
                                .default(
                                    platformAlertsPartialUpdateBodyThreeSourceConfigOneConditionThresholdNameDefault
                                )
                                .describe("The threshold's name, shown with its bounds on the insight."),
                            detector: zod
                                .union([zod.record(zod.string(), zod.unknown()), zod.null()])
                                .optional()
                                .describe(
                                    "The anomaly detector the alert uses in place of its threshold, or null for a threshold alert. It can't change through this API."
                                ),
                        })
                        .describe("The bound the insight's value is checked against."),
                    config: zod
                        .union([zod.record(zod.string(), zod.unknown()), zod.null()])
                        .optional()
                        .describe(
                            "Which part of the insight the alert reads, such as the series and whether the current interval counts. It can't change through this API."
                        ),
                    skip_weekend: zod
                        .boolean()
                        .default(platformAlertsPartialUpdateBodyThreeSourceConfigOneSkipWeekendDefault)
                        .describe("Whether checks skip Saturdays and Sundays. It can't change through this API."),
                    evaluation_delay_intervals: zod
                        .number()
                        .min(platformAlertsPartialUpdateBodyThreeSourceConfigOneEvaluationDelayIntervalsMin)
                        .default(platformAlertsPartialUpdateBodyThreeSourceConfigOneEvaluationDelayIntervalsDefault)
                        .describe(
                            "How many of the most recent intervals a check leaves out, so late data can arrive. It can't change through this API."
                        ),
                    investigation_agent_enabled: zod
                        .boolean()
                        .default(platformAlertsPartialUpdateBodyThreeSourceConfigOneInvestigationAgentEnabledDefault)
                        .describe(
                            "Whether an AI agent investigates each firing of an anomaly alert. It can't change through this API."
                        ),
                    investigation_gates_notifications: zod
                        .boolean()
                        .default(
                            platformAlertsPartialUpdateBodyThreeSourceConfigOneInvestigationGatesNotificationsDefault
                        )
                        .describe(
                            "Whether a firing waits for the agent's verdict, and is dropped when the agent calls it a false positive. It can't change through this API."
                        ),
                    investigation_inconclusive_action: zod
                        .enum(['notify', 'suppress'])
                        .default(
                            platformAlertsPartialUpdateBodyThreeSourceConfigOneInvestigationInconclusiveActionDefault
                        )
                        .describe(
                            "What a waiting firing does when the agent's verdict is inconclusive. It can't change through this API."
                        ),
                })
                .optional()
                .describe('Settings for a insight alert. The bound the alert is evaluated against is under condition.'),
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
                        .max(platformAlertsPartialUpdateBodyThreeGroupingOneMaxInstancesMax)
                        .default(platformAlertsPartialUpdateBodyThreeGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsPartialUpdateBodyThreeGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances.'),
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
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyThreeEvaluationPeriodsMax)
                .optional()
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyThreeDatapointsToAlarmMax)
                .optional()
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsPartialUpdateBodyThreeCooldownMinutesMin)
                .max(platformAlertsPartialUpdateBodyThreeCooldownMinutesMax)
                .optional()
                .describe('Minimum minutes between notifications for the same alert.'),
            send_resolved: zod
                .boolean()
                .optional()
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close.'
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
        .describe('The settings an edit can change. Each source kind subclasses it with a typed `source_config`.'),
    zod
        .object({
            source_kind: zod
                .enum(['logs'])
                .describe(
                    'Product whose data the alert evaluates. It cannot change, so it must match the stored value.'
                ),
            name: zod
                .string()
                .max(platformAlertsPartialUpdateBodyFourNameMax)
                .optional()
                .describe('Human-readable name of the alert.'),
            enabled: zod.boolean().optional().describe('Whether the alert is evaluated on schedule.'),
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoOperatorDefault
                                                                ),
                                                            type: zod
                                                                .literal('event')
                                                                .default(
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemThreeTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFourTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFiveTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSixTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSevenTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightKeyDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightOperatorDefault
                                                                ),
                                                            type: zod
                                                                .literal('cohort')
                                                                .default(
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemNineTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnezeroTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneoneTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnetwoTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeOperatorDefault
                                                                )
                                                                .describe(
                                                                    'Only flag_evaluates_to operator is allowed for flag dependencies'
                                                                ),
                                                            type: zod
                                                                .literal('flag')
                                                                .default(
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefourTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefiveTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesixTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesevenTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneeightTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwozeroTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwotwoTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwothreeTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofourTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneOperatorDefault
                                                                                    ),
                                                                                type: zod
                                                                                    .literal('event')
                                                                                    .default(
                                                                                        platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemTwoTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemThreeTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFourTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFiveTypeDefault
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
                                                                    platformAlertsPartialUpdateBodyFourSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveTypeDefault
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
                                .min(platformAlertsPartialUpdateBodyFourSourceConfigOneConditionThresholdCountMin)
                                .max(platformAlertsPartialUpdateBodyFourSourceConfigOneConditionThresholdCountMax)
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
                .optional()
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
                        .max(platformAlertsPartialUpdateBodyFourGroupingOneMaxInstancesMax)
                        .default(platformAlertsPartialUpdateBodyFourGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsPartialUpdateBodyFourGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances.'),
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
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyFourEvaluationPeriodsMax)
                .optional()
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyFourDatapointsToAlarmMax)
                .optional()
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsPartialUpdateBodyFourCooldownMinutesMin)
                .max(platformAlertsPartialUpdateBodyFourCooldownMinutesMax)
                .optional()
                .describe('Minimum minutes between notifications for the same alert.'),
            send_resolved: zod
                .boolean()
                .optional()
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close.'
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
        .describe('The settings an edit can change. Each source kind subclasses it with a typed `source_config`.'),
    zod
        .object({
            source_kind: zod
                .enum(['metrics'])
                .describe(
                    'Product whose data the alert evaluates. It cannot change, so it must match the stored value.'
                ),
            name: zod
                .string()
                .max(platformAlertsPartialUpdateBodyFiveNameMax)
                .optional()
                .describe('Human-readable name of the alert.'),
            enabled: zod.boolean().optional().describe('Whether the alert is evaluated on schedule.'),
            source_config: zod
                .object({
                    query: zod
                        .string()
                        .min(1)
                        .max(platformAlertsPartialUpdateBodyFiveSourceConfigOneQueryMax)
                        .describe(
                            "A PromQL expression over this project's metrics. Each series it returns is one group. For a threshold condition, leave the comparison out of the expression."
                        ),
                    condition: zod
                        .object({
                            kind: zod
                                .enum(['threshold', 'present'])
                                .default(platformAlertsPartialUpdateBodyFiveSourceConfigOneConditionKindDefault)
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
                .optional()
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
                        .max(platformAlertsPartialUpdateBodyFiveGroupingOneMaxInstancesMax)
                        .default(platformAlertsPartialUpdateBodyFiveGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsPartialUpdateBodyFiveGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances.'),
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
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyFiveEvaluationPeriodsMax)
                .optional()
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyFiveDatapointsToAlarmMax)
                .optional()
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsPartialUpdateBodyFiveCooldownMinutesMin)
                .max(platformAlertsPartialUpdateBodyFiveCooldownMinutesMax)
                .optional()
                .describe('Minimum minutes between notifications for the same alert.'),
            send_resolved: zod
                .boolean()
                .optional()
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close.'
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
        .describe('The settings an edit can change. Each source kind subclasses it with a typed `source_config`.'),
    zod
        .object({
            source_kind: zod
                .enum(['traces'])
                .describe(
                    'Product whose data the alert evaluates. It cannot change, so it must match the stored value.'
                ),
            name: zod
                .string()
                .max(platformAlertsPartialUpdateBodySixNameMax)
                .optional()
                .describe('Human-readable name of the alert.'),
            enabled: zod.boolean().optional().describe('Whether the alert is evaluated on schedule.'),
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoOperatorDefault
                                                                ),
                                                            type: zod
                                                                .literal('event')
                                                                .default(
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwoTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemThreeTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFourTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemFiveTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSixTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemSevenTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightKeyDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightOperatorDefault
                                                                ),
                                                            type: zod
                                                                .literal('cohort')
                                                                .default(
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemEightTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemNineTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnezeroTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneoneTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnetwoTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeOperatorDefault
                                                                )
                                                                .describe(
                                                                    'Only flag_evaluates_to operator is allowed for flag dependencies'
                                                                ),
                                                            type: zod
                                                                .literal('flag')
                                                                .default(
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnethreeTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefourTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnefiveTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesixTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOnesevenTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemOneeightTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwozeroTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwotwoTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwothreeTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofourTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneOperatorDefault
                                                                                    ),
                                                                                type: zod
                                                                                    .literal('event')
                                                                                    .default(
                                                                                        platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemOneTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemTwoTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemThreeTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFourTypeDefault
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
                                                                                        platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveEventFiltersOneItemFiveTypeDefault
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
                                                                    platformAlertsPartialUpdateBodySixSourceConfigOneFiltersFilterGroupOneValuesItemValuesItemTwofiveTypeDefault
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
                                .min(platformAlertsPartialUpdateBodySixSourceConfigOneConditionThresholdMin)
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
                .optional()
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
                        .max(platformAlertsPartialUpdateBodySixGroupingOneMaxInstancesMax)
                        .default(platformAlertsPartialUpdateBodySixGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsPartialUpdateBodySixGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances.'),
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
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodySixEvaluationPeriodsMax)
                .optional()
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodySixDatapointsToAlarmMax)
                .optional()
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsPartialUpdateBodySixCooldownMinutesMin)
                .max(platformAlertsPartialUpdateBodySixCooldownMinutesMax)
                .optional()
                .describe('Minimum minutes between notifications for the same alert.'),
            send_resolved: zod
                .boolean()
                .optional()
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close.'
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
        .describe('The settings an edit can change. Each source kind subclasses it with a typed `source_config`.'),
    zod
        .object({
            source_kind: zod
                .enum(['warehouse_destination'])
                .describe(
                    'Product whose data the alert evaluates. It cannot change, so it must match the stored value.'
                ),
            name: zod
                .string()
                .max(platformAlertsPartialUpdateBodySevenNameMax)
                .optional()
                .describe('Human-readable name of the alert.'),
            enabled: zod.boolean().optional().describe('Whether the alert is evaluated on schedule.'),
            source_config: zod
                .object({
                    destination_ids: zod
                        .array(zod.string())
                        .max(platformAlertsPartialUpdateBodySevenSourceConfigOneDestinationIdsMax)
                        .optional()
                        .describe(
                            'Warehouse destinations the alert watches. Empty watches every destination in the project, including destinations added later. The grouping must be by_result_labels with keys [destination_id].'
                        ),
                    email_project_members: zod
                        .boolean()
                        .default(platformAlertsPartialUpdateBodySevenSourceConfigOneEmailProjectMembersDefault)
                        .describe(
                            'Whether project members who get data pipeline error emails also get an email when this alert fires or resolves.'
                        ),
                })
                .optional()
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
                        .max(platformAlertsPartialUpdateBodySevenGroupingOneMaxInstancesMax)
                        .default(platformAlertsPartialUpdateBodySevenGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsPartialUpdateBodySevenGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances.'),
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
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodySevenEvaluationPeriodsMax)
                .optional()
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodySevenDatapointsToAlarmMax)
                .optional()
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsPartialUpdateBodySevenCooldownMinutesMin)
                .max(platformAlertsPartialUpdateBodySevenCooldownMinutesMax)
                .optional()
                .describe('Minimum minutes between notifications for the same alert.'),
            send_resolved: zod
                .boolean()
                .optional()
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close.'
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
        .describe('The settings an edit can change. Each source kind subclasses it with a typed `source_config`.'),
    zod
        .object({
            source_kind: zod
                .enum(['warehouse_source'])
                .describe(
                    'Product whose data the alert evaluates. It cannot change, so it must match the stored value.'
                ),
            name: zod
                .string()
                .max(platformAlertsPartialUpdateBodyEightNameMax)
                .optional()
                .describe('Human-readable name of the alert.'),
            enabled: zod.boolean().optional().describe('Whether the alert is evaluated on schedule.'),
            source_config: zod
                .object({
                    source_ids: zod
                        .array(zod.string())
                        .max(platformAlertsPartialUpdateBodyEightSourceConfigOneSourceIdsMax)
                        .optional()
                        .describe(
                            'Warehouse sources the alert watches. Empty watches every source in the project, including sources added later.'
                        ),
                    group_by: zod
                        .enum(['schema', 'source'])
                        .default(platformAlertsPartialUpdateBodyEightSourceConfigOneGroupByDefault)
                        .describe(
                            'schema keeps one alert instance, and sends one message, per failing table. source keeps one per source, whatever number of its tables fail. The grouping must be by_result_labels with keys [schema_id] or [source_id] to match.'
                        ),
                    include_billing_limits: zod
                        .boolean()
                        .default(platformAlertsPartialUpdateBodyEightSourceConfigOneIncludeBillingLimitsDefault)
                        .describe(
                            "Whether a table that stops syncing at the project's billing limit also fires the alert."
                        ),
                    email_project_members: zod
                        .boolean()
                        .default(platformAlertsPartialUpdateBodyEightSourceConfigOneEmailProjectMembersDefault)
                        .describe(
                            'Whether project members who get data pipeline error emails also get an email when this alert fires or resolves.'
                        ),
                })
                .optional()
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
                        .max(platformAlertsPartialUpdateBodyEightGroupingOneMaxInstancesMax)
                        .default(platformAlertsPartialUpdateBodyEightGroupingOneMaxInstancesDefault)
                        .describe(
                            'Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.'
                        ),
                    on_overflow: zod
                        .enum(['degrade_visible'])
                        .describe('\* `degrade_visible` - Degrade visible')
                        .default(platformAlertsPartialUpdateBodyEightGroupingOneOnOverflowDefault)
                        .describe(
                            'What happens to groups past max_instances. degrade_visible names how many were left out.\n\n\* `degrade_visible` - Degrade visible'
                        ),
                })
                .optional()
                .describe('How the alert splits its results into instances.'),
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
                    'Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. Null means no quiet hours.'
                ),
            evaluation_periods: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyEightEvaluationPeriodsMax)
                .optional()
                .describe(
                    'Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; metrics alerts allow up to 1441.'
                ),
            datapoints_to_alarm: zod
                .number()
                .min(1)
                .max(platformAlertsPartialUpdateBodyEightDatapointsToAlarmMax)
                .optional()
                .describe(
                    'Number of breaching checks within evaluation_periods required to fire. Cannot exceed evaluation_periods.'
                ),
            cooldown_minutes: zod
                .number()
                .min(platformAlertsPartialUpdateBodyEightCooldownMinutesMin)
                .max(platformAlertsPartialUpdateBodyEightCooldownMinutesMax)
                .optional()
                .describe('Minimum minutes between notifications for the same alert.'),
            send_resolved: zod
                .boolean()
                .optional()
                .describe(
                    'False stops the message destinations get when a firing ends. True sends the resolve messages the source sends, and insight alerts send none. Incident destinations always get the resolve, so their incidents close.'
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
        .describe('The settings an edit can change. Each source kind subclasses it with a typed `source_config`.'),
])

/**
 * Delete an alert the platform owns, with its destinations.
 * @summary Delete an alert
 */
export const PlatformAlertsDestroyParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * List the notification destinations of an alert.
 */
export const PlatformAlertsDestinationsListParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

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

/**
 * Delete notification destinations of an alert.
 */
export const PlatformAlertsDestinationsDeleteCreateParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const platformAlertsDestinationsDeleteCreateBodyDestinationIdsMax = 100

export const PlatformAlertsDestinationsDeleteCreateBody = () => zod.object({
    destination_ids: zod
        .array(zod.string())
        .min(1)
        .max(platformAlertsDestinationsDeleteCreateBodyDestinationIdsMax)
        .describe('IDs of the destinations to delete, as the list endpoint returns them.'),
})
