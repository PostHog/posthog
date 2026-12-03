// AUTO-GENERATED from products/logs/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/logs/api'
import hooks_logsGroupBy from '@/tools/logs/groupByRedactionHooks'
import hooks_queryLogs from '@/tools/logs/queryLogsHooks'
import hooks_logsAttributeValuesList from '@/tools/logs/redactCredentialsHooks'
import hooks_logsContext from '@/tools/logs/redactCredentialsHooks'
import hooks_logsFacetValuesCreate from '@/tools/logs/redactCredentialsHooks'
import hooks_logsImpact from '@/tools/logs/redactCredentialsHooks'
import hooks_logsPatterns from '@/tools/logs/redactCredentialsHooks'
import hooks_logsPatternsDiff from '@/tools/logs/redactCredentialsHooks'
import { transformRequestBody, withToolHooks } from '@/tools/tool-hooks'
import { withPostHogUrl, pickResponseFields, omitResponseFields, type WithPostHogUrl } from '@/tools/tool-utils'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const LogsAlertsCreateSchema = () => {
    const LogsAlertsCreateBody = orvalSchemas.LogsAlertsCreateBody()
    return LogsAlertsCreateBody
}

const logsAlertsCreate = (): ToolBase<ReturnType<typeof LogsAlertsCreateSchema>, Schemas.LogsAlertConfiguration> => ({
    name: 'logs-alerts-create',
    schema: LogsAlertsCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.name !== undefined) {
            body['name'] = params.name
        }
        if (params.enabled !== undefined) {
            body['enabled'] = params.enabled
        }
        if (params.filters !== undefined) {
            body['filters'] = params.filters
        }
        if (params.threshold_count !== undefined) {
            body['threshold_count'] = params.threshold_count
        }
        if (params.threshold_operator !== undefined) {
            body['threshold_operator'] = params.threshold_operator
        }
        if (params.window_minutes !== undefined) {
            body['window_minutes'] = params.window_minutes
        }
        if (params.evaluation_periods !== undefined) {
            body['evaluation_periods'] = params.evaluation_periods
        }
        if (params.datapoints_to_alarm !== undefined) {
            body['datapoints_to_alarm'] = params.datapoints_to_alarm
        }
        if (params.cooldown_minutes !== undefined) {
            body['cooldown_minutes'] = params.cooldown_minutes
        }
        if (params.schedule_restriction !== undefined) {
            body['schedule_restriction'] = params.schedule_restriction
        }
        if (params.snooze_until !== undefined) {
            body['snooze_until'] = params.snooze_until
        }
        if (params.grouping !== undefined) {
            body['grouping'] = params.grouping
        }
        if (params.labels !== undefined) {
            body['labels'] = params.labels
        }
        if (params.annotations !== undefined) {
            body['annotations'] = params.annotations
        }
        if (params.send_resolved !== undefined) {
            body['send_resolved'] = params.send_resolved
        }
        const result = await context.api.request<Schemas.LogsAlertConfiguration>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/`,
            body,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'name',
            'enabled',
            'state',
            'filters',
            'threshold_count',
            'threshold_operator',
            'window_minutes',
            'check_interval_minutes',
            'evaluation_periods',
            'datapoints_to_alarm',
            'cooldown_minutes',
            'schedule_restriction',
            'snooze_until',
            'grouping',
            'labels',
            'annotations',
            'send_resolved',
            'platform_owned',
            'next_check_at',
            'last_notified_at',
            'last_checked_at',
            'consecutive_failures',
            'last_error_message',
            'created_at',
            'updated_at',
        ]) as typeof result
        return filtered
    },
})

const LogsAlertsDestinationsCreateSchema = () => {
    const LogsAlertsDestinationsCreateBody = orvalSchemas.LogsAlertsDestinationsCreateBody()
    const LogsAlertsDestinationsCreateParams = orvalSchemas.LogsAlertsDestinationsCreateParams()
    return LogsAlertsDestinationsCreateParams.omit({ project_id: true })
        .extend(LogsAlertsDestinationsCreateBody.shape)
        .extend({
            type: LogsAlertsDestinationsCreateBody.shape['type'].describe(
                'Destination type. Use slack, webhook, teams, or pagerduty. Slack requires slack_workspace_id and slack_channel_id. Webhook and teams require webhook_url. PagerDuty requires pagerduty_routing_key.'
            ),
            slack_workspace_id: LogsAlertsDestinationsCreateBody.shape['slack_workspace_id'].describe(
                'Slack workspace integration ID. Required when type is slack.'
            ),
            slack_channel_id: LogsAlertsDestinationsCreateBody.shape['slack_channel_id'].describe(
                'Slack channel ID. Required when type is slack.'
            ),
            slack_channel_name: LogsAlertsDestinationsCreateBody.shape['slack_channel_name'].describe(
                'Optional Slack channel name used for display.'
            ),
            webhook_url: LogsAlertsDestinationsCreateBody.shape['webhook_url'].describe(
                'Required when type is webhook or teams.'
            ),
            pagerduty_routing_key: LogsAlertsDestinationsCreateBody.shape['pagerduty_routing_key'].describe(
                'The 32-character integration key of an Events API v2 integration on the PagerDuty service. Required when type is pagerduty.'
            ),
            pagerduty_severity: LogsAlertsDestinationsCreateBody.shape['pagerduty_severity'].describe(
                'Incident severity for PagerDuty. One of critical, error, warning, info. Defaults to critical.'
            ),
            pagerduty_region: LogsAlertsDestinationsCreateBody.shape['pagerduty_region'].describe(
                'PagerDuty service region, us or eu. Defaults to us.'
            ),
        })
}

const logsAlertsDestinationsCreate = (): ToolBase<
    ReturnType<typeof LogsAlertsDestinationsCreateSchema>,
    Schemas.LogsAlertCreatedDestinationResponse
> => ({
    name: 'logs-alerts-destinations-create',
    schema: LogsAlertsDestinationsCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsDestinationsCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.type !== undefined) {
            body['type'] = params.type
        }
        if (params.slack_workspace_id !== undefined) {
            body['slack_workspace_id'] = params.slack_workspace_id
        }
        if (params.slack_channel_id !== undefined) {
            body['slack_channel_id'] = params.slack_channel_id
        }
        if (params.slack_channel_name !== undefined) {
            body['slack_channel_name'] = params.slack_channel_name
        }
        if (params.webhook_url !== undefined) {
            body['webhook_url'] = params.webhook_url
        }
        if (params.pagerduty_routing_key !== undefined) {
            body['pagerduty_routing_key'] = params.pagerduty_routing_key
        }
        if (params.pagerduty_severity !== undefined) {
            body['pagerduty_severity'] = params.pagerduty_severity
        }
        if (params.pagerduty_region !== undefined) {
            body['pagerduty_region'] = params.pagerduty_region
        }
        const result = await context.api.request<Schemas.LogsAlertCreatedDestinationResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/${encodeURIComponent(String(params.id))}/destinations/`,
            body,
        })
        const filtered = pickResponseFields(result, ['id', 'hog_function_ids']) as typeof result
        return filtered
    },
})

const LogsAlertsDestinationsDeleteCreateSchema = () => {
    const LogsAlertsDestinationsDeleteCreateBody = orvalSchemas.LogsAlertsDestinationsDeleteCreateBody()
    const LogsAlertsDestinationsDeleteCreateParams = orvalSchemas.LogsAlertsDestinationsDeleteCreateParams()
    return LogsAlertsDestinationsDeleteCreateParams.omit({ project_id: true }).extend(
        LogsAlertsDestinationsDeleteCreateBody.shape
    )
}

const logsAlertsDestinationsDeleteCreate = (): ToolBase<
    ReturnType<typeof LogsAlertsDestinationsDeleteCreateSchema>,
    unknown
> => ({
    name: 'logs-alerts-destinations-delete-create',
    schema: LogsAlertsDestinationsDeleteCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsDestinationsDeleteCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.hog_function_ids !== undefined) {
            body['hog_function_ids'] = params.hog_function_ids
        }
        if (params.destination_ids !== undefined) {
            body['destination_ids'] = params.destination_ids
        }
        const result = await context.api.request<unknown>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/${encodeURIComponent(String(params.id))}/destinations/delete/`,
            body,
        })
        return result
    },
})

const LogsAlertsDestroySchema = () => {
    const LogsAlertsDestroyParams = orvalSchemas.LogsAlertsDestroyParams()
    return LogsAlertsDestroyParams.omit({ project_id: true })
}

const logsAlertsDestroy = (): ToolBase<ReturnType<typeof LogsAlertsDestroySchema>, unknown> => ({
    name: 'logs-alerts-destroy',
    schema: LogsAlertsDestroySchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsDestroySchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<unknown>({
            method: 'DELETE',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/${encodeURIComponent(String(params.id))}/`,
        })
        return result
    },
})

const LogsAlertsEventsListSchema = () => {
    const LogsAlertsEventsListParams = orvalSchemas.LogsAlertsEventsListParams()
    const LogsAlertsEventsListQueryParams = orvalSchemas.LogsAlertsEventsListQueryParams()
    return LogsAlertsEventsListParams.omit({ project_id: true }).extend(LogsAlertsEventsListQueryParams.shape)
}

const logsAlertsEventsList = (): ToolBase<
    ReturnType<typeof LogsAlertsEventsListSchema>,
    WithPostHogUrl<Schemas.PaginatedLogsAlertEventList>
> => ({
    name: 'logs-alerts-events-list',
    schema: LogsAlertsEventsListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsEventsListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.PaginatedLogsAlertEventList>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/${encodeURIComponent(String(params.id))}/events/`,
            query: {
                limit: params.limit,
                offset: params.offset,
            },
        })
        const filtered = {
            ...result,
            results: (result.results ?? []).map((item: any) =>
                pickResponseFields(item, [
                    'id',
                    'created_at',
                    'kind',
                    'state_before',
                    'state_after',
                    'threshold_breached',
                    'result_count',
                    'error_message',
                    'query_duration_ms',
                ])
            ),
        } as typeof result
        return await withPostHogUrl(context, filtered, '/logs')
    },
})

const LogsAlertsListSchema = () => {
    const LogsAlertsListQueryParams = orvalSchemas.LogsAlertsListQueryParams()
    return LogsAlertsListQueryParams
}

const logsAlertsList = (): ToolBase<
    ReturnType<typeof LogsAlertsListSchema>,
    WithPostHogUrl<Schemas.PaginatedLogsAlertConfigurationList>
> => ({
    name: 'logs-alerts-list',
    schema: LogsAlertsListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.PaginatedLogsAlertConfigurationList>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/`,
            query: {
                created_by: params.created_by,
                limit: params.limit,
                offset: params.offset,
            },
        })
        const filtered = {
            ...result,
            results: (result.results ?? []).map((item: any) =>
                pickResponseFields(item, [
                    'id',
                    'name',
                    'enabled',
                    'state',
                    'threshold_count',
                    'threshold_operator',
                    'window_minutes',
                    'schedule_restriction',
                    'grouping',
                    'labels',
                    'annotations',
                    'send_resolved',
                    'platform_owned',
                    'created_at',
                    'updated_at',
                ])
            ),
        } as typeof result
        return await withPostHogUrl(context, filtered, '/logs')
    },
})

const LogsAlertsPartialUpdateSchema = () => {
    const LogsAlertsPartialUpdateBody = orvalSchemas.LogsAlertsPartialUpdateBody()
    const LogsAlertsPartialUpdateParams = orvalSchemas.LogsAlertsPartialUpdateParams()
    return LogsAlertsPartialUpdateParams.omit({ project_id: true }).extend(LogsAlertsPartialUpdateBody.shape)
}

const logsAlertsPartialUpdate = (): ToolBase<
    ReturnType<typeof LogsAlertsPartialUpdateSchema>,
    Schemas.LogsAlertConfiguration
> => ({
    name: 'logs-alerts-partial-update',
    schema: LogsAlertsPartialUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsPartialUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.name !== undefined) {
            body['name'] = params.name
        }
        if (params.enabled !== undefined) {
            body['enabled'] = params.enabled
        }
        if (params.filters !== undefined) {
            body['filters'] = params.filters
        }
        if (params.threshold_count !== undefined) {
            body['threshold_count'] = params.threshold_count
        }
        if (params.threshold_operator !== undefined) {
            body['threshold_operator'] = params.threshold_operator
        }
        if (params.window_minutes !== undefined) {
            body['window_minutes'] = params.window_minutes
        }
        if (params.evaluation_periods !== undefined) {
            body['evaluation_periods'] = params.evaluation_periods
        }
        if (params.datapoints_to_alarm !== undefined) {
            body['datapoints_to_alarm'] = params.datapoints_to_alarm
        }
        if (params.cooldown_minutes !== undefined) {
            body['cooldown_minutes'] = params.cooldown_minutes
        }
        if (params.schedule_restriction !== undefined) {
            body['schedule_restriction'] = params.schedule_restriction
        }
        if (params.snooze_until !== undefined) {
            body['snooze_until'] = params.snooze_until
        }
        if (params.grouping !== undefined) {
            body['grouping'] = params.grouping
        }
        if (params.labels !== undefined) {
            body['labels'] = params.labels
        }
        if (params.annotations !== undefined) {
            body['annotations'] = params.annotations
        }
        if (params.send_resolved !== undefined) {
            body['send_resolved'] = params.send_resolved
        }
        const result = await context.api.request<Schemas.LogsAlertConfiguration>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/${encodeURIComponent(String(params.id))}/`,
            body,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'name',
            'enabled',
            'state',
            'filters',
            'threshold_count',
            'threshold_operator',
            'window_minutes',
            'check_interval_minutes',
            'evaluation_periods',
            'datapoints_to_alarm',
            'cooldown_minutes',
            'schedule_restriction',
            'snooze_until',
            'grouping',
            'labels',
            'annotations',
            'send_resolved',
            'platform_owned',
            'next_check_at',
            'last_notified_at',
            'last_checked_at',
            'consecutive_failures',
            'last_error_message',
            'created_at',
            'updated_at',
        ]) as typeof result
        return filtered
    },
})

const LogsAlertsRetrieveSchema = () => {
    const LogsAlertsRetrieveParams = orvalSchemas.LogsAlertsRetrieveParams()
    return LogsAlertsRetrieveParams.omit({ project_id: true })
}

const logsAlertsRetrieve = (): ToolBase<
    ReturnType<typeof LogsAlertsRetrieveSchema>,
    Schemas.LogsAlertConfigurationDetail
> => ({
    name: 'logs-alerts-retrieve',
    schema: LogsAlertsRetrieveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsRetrieveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.LogsAlertConfigurationDetail>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/${encodeURIComponent(String(params.id))}/`,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'name',
            'enabled',
            'state',
            'filters',
            'threshold_count',
            'threshold_operator',
            'window_minutes',
            'check_interval_minutes',
            'evaluation_periods',
            'datapoints_to_alarm',
            'cooldown_minutes',
            'schedule_restriction',
            'snooze_until',
            'grouping',
            'labels',
            'annotations',
            'send_resolved',
            'platform_owned',
            'next_check_at',
            'last_notified_at',
            'last_checked_at',
            'consecutive_failures',
            'last_error_message',
            'created_at',
            'updated_at',
        ]) as typeof result
        return filtered
    },
})

const LogsAlertsSimulateCreateSchema = () => {
    const LogsAlertsSimulateCreateBody = orvalSchemas.LogsAlertsSimulateCreateBody()
    return LogsAlertsSimulateCreateBody
}

const logsAlertsSimulateCreate = (): ToolBase<
    ReturnType<typeof LogsAlertsSimulateCreateSchema>,
    Schemas.LogsAlertSimulateResponse
> => ({
    name: 'logs-alerts-simulate-create',
    schema: LogsAlertsSimulateCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAlertsSimulateCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.filters !== undefined) {
            body['filters'] = params.filters
        }
        if (params.threshold_count !== undefined) {
            body['threshold_count'] = params.threshold_count
        }
        if (params.threshold_operator !== undefined) {
            body['threshold_operator'] = params.threshold_operator
        }
        if (params.window_minutes !== undefined) {
            body['window_minutes'] = params.window_minutes
        }
        if (params.check_interval_minutes !== undefined) {
            body['check_interval_minutes'] = params.check_interval_minutes
        }
        if (params.evaluation_periods !== undefined) {
            body['evaluation_periods'] = params.evaluation_periods
        }
        if (params.datapoints_to_alarm !== undefined) {
            body['datapoints_to_alarm'] = params.datapoints_to_alarm
        }
        if (params.cooldown_minutes !== undefined) {
            body['cooldown_minutes'] = params.cooldown_minutes
        }
        if (params.date_from !== undefined) {
            body['date_from'] = params.date_from
        }
        const result = await context.api.request<Schemas.LogsAlertSimulateResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/alerts/simulate/`,
            body,
        })
        const filtered = pickResponseFields(result, [
            'buckets',
            'fire_count',
            'resolve_count',
            'total_buckets',
            'threshold_count',
            'threshold_operator',
        ]) as typeof result
        return filtered
    },
})

const LogsAnomaliesScanSchema = () => {
    const LogsAnomaliesScanCreateBody = orvalSchemas.LogsAnomaliesScanCreateBody()
    return LogsAnomaliesScanCreateBody
}

const logsAnomaliesScan = (): ToolBase<
    ReturnType<typeof LogsAnomaliesScanSchema>,
    Schemas.LogsAnomalyScanResponse
> => ({
    name: 'logs-anomalies-scan',
    schema: LogsAnomaliesScanSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAnomaliesScanSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.serviceName !== undefined) {
            body['serviceName'] = params.serviceName
        }
        if (params.dateRange !== undefined) {
            body['dateRange'] = params.dateRange
        }
        const result = await context.api.request<Schemas.LogsAnomalyScanResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/anomalies/scan/`,
            body,
        })
        const filtered = omitResponseFields(result, ['series.*.buckets']) as typeof result
        return filtered
    },
})

const LogsAnomaliesSeriesBandsSchema = () => {
    const LogsAnomaliesSeriesBandsCreateBody = orvalSchemas.LogsAnomaliesSeriesBandsCreateBody()
    return LogsAnomaliesSeriesBandsCreateBody
}

const logsAnomaliesSeriesBands = (): ToolBase<
    ReturnType<typeof LogsAnomaliesSeriesBandsSchema>,
    Schemas.LogsSeriesBandsResponse
> => ({
    name: 'logs-anomalies-series-bands',
    schema: LogsAnomaliesSeriesBandsSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAnomaliesSeriesBandsSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.serviceName !== undefined) {
            body['serviceName'] = params.serviceName
        }
        if (params.dateRange !== undefined) {
            body['dateRange'] = params.dateRange
        }
        if (params.intervalMinutes !== undefined) {
            body['intervalMinutes'] = params.intervalMinutes
        }
        const result = await context.api.request<Schemas.LogsSeriesBandsResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/anomalies/series_bands/`,
            body,
        })
        return result
    },
})

const LogsAttributeValuesListSchema = () => {
    const LogsValuesRetrieveQueryParams = orvalSchemas.LogsValuesRetrieveQueryParams()
    return LogsValuesRetrieveQueryParams
}

const logsAttributeValuesList = (): ToolBase<
    ReturnType<typeof LogsAttributeValuesListSchema>,
    Schemas._LogsValuesResponse
> => ({
    name: 'logs-attribute-values-list',
    schema: LogsAttributeValuesListSchema(),
    handler: withToolHooks(
        hooks_logsAttributeValuesList,
        async (context: Context, params: z.infer<ReturnType<typeof LogsAttributeValuesListSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const result = await context.api.request<Schemas._LogsValuesResponse>({
                method: 'GET',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/values/`,
                query: {
                    attribute_type: params.attribute_type,
                    dateRange: params.dateRange,
                    filterGroup: params.filterGroup,
                    key: params.key,
                    serviceNames: params.serviceNames,
                    value: params.value,
                },
            })
            const filtered = pickResponseFields(result, ['results']) as typeof result
            return filtered
        }
    ),
})

const LogsAttributesListSchema = () => {
    const LogsAttributesRetrieveQueryParams = orvalSchemas.LogsAttributesRetrieveQueryParams()
    return LogsAttributesRetrieveQueryParams.omit({ date_from: true, date_to: true })
}

const logsAttributesList = (): ToolBase<
    ReturnType<typeof LogsAttributesListSchema>,
    Schemas._LogsAttributesResponse
> => ({
    name: 'logs-attributes-list',
    schema: LogsAttributesListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsAttributesListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas._LogsAttributesResponse>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/attributes/`,
            query: {
                attribute_type: params.attribute_type,
                dateRange: params.dateRange,
                filterGroup: params.filterGroup,
                keys: params.keys,
                limit: params.limit,
                offset: params.offset,
                search: params.search,
                search_values: params.search_values,
                serviceNames: params.serviceNames,
            },
        })
        const filtered = pickResponseFields(result, ['results', 'count']) as typeof result
        return filtered
    },
})

const LogsContextSchema = () => {
    const LogsContextCreateBody = orvalSchemas.LogsContextCreateBody()
    return LogsContextCreateBody
}

const logsContext = (): ToolBase<ReturnType<typeof LogsContextSchema>, Schemas.LogsContextResponse> => ({
    name: 'logs-context',
    schema: LogsContextSchema(),
    handler: withToolHooks(
        hooks_logsContext,
        async (context: Context, params: z.infer<ReturnType<typeof LogsContextSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            const result = await context.api.request<Schemas.LogsContextResponse>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/context/`,
                body: await transformRequestBody(hooks_logsContext, context, params, body),
            })
            return result
        }
    ),
})

const LogsCountSchema = () => {
    const LogsCountCreateBody = orvalSchemas.LogsCountCreateBody()
    return LogsCountCreateBody
}

const logsCount = (): ToolBase<ReturnType<typeof LogsCountSchema>, Schemas._LogsCountResponse> => ({
    name: 'logs-count',
    schema: LogsCountSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsCountSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.query !== undefined) {
            body['query'] = params.query
        }
        const result = await context.api.request<Schemas._LogsCountResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/count/`,
            body,
        })
        const filtered = pickResponseFields(result, ['count']) as typeof result
        return filtered
    },
})

const LogsCountRangesSchema = () => {
    const LogsCountRangesCreateBody = orvalSchemas.LogsCountRangesCreateBody()
    return LogsCountRangesCreateBody
}

const logsCountRanges = (): ToolBase<ReturnType<typeof LogsCountRangesSchema>, Schemas._LogsCountRangesResponse> => ({
    name: 'logs-count-ranges',
    schema: LogsCountRangesSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsCountRangesSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.query !== undefined) {
            body['query'] = params.query
        }
        const result = await context.api.request<Schemas._LogsCountRangesResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/count-ranges/`,
            body,
        })
        const filtered = pickResponseFields(result, ['ranges', 'interval']) as typeof result
        return filtered
    },
})

const LogsFacetValuesCreateSchema = () => {
    const LogsFacetValuesCreateBody = orvalSchemas.LogsFacetValuesCreateBody()
    return LogsFacetValuesCreateBody
}

const logsFacetValuesCreate = (): ToolBase<
    ReturnType<typeof LogsFacetValuesCreateSchema>,
    Schemas._LogsFacetValuesResponse
> => ({
    name: 'logs-facet-values-create',
    schema: LogsFacetValuesCreateSchema(),
    handler: withToolHooks(
        hooks_logsFacetValuesCreate,
        async (context: Context, params: z.infer<ReturnType<typeof LogsFacetValuesCreateSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            const result = await context.api.request<Schemas._LogsFacetValuesResponse>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/facet_values/`,
                body: await transformRequestBody(hooks_logsFacetValuesCreate, context, params, body),
            })
            const filtered = pickResponseFields(result, ['results']) as typeof result
            return filtered
        }
    ),
})

const LogsGroupBySchema = () => {
    const LogsGroupByCreateBody = orvalSchemas.LogsGroupByCreateBody()
    return LogsGroupByCreateBody
}

const logsGroupBy = (): ToolBase<ReturnType<typeof LogsGroupBySchema>, Schemas._LogsGroupByResponse> => ({
    name: 'logs-group-by',
    schema: LogsGroupBySchema(),
    handler: withToolHooks(
        hooks_logsGroupBy,
        async (context: Context, params: z.infer<ReturnType<typeof LogsGroupBySchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            const result = await context.api.request<Schemas._LogsGroupByResponse>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/group-by/`,
                body: await transformRequestBody(hooks_logsGroupBy, context, params, body),
            })
            const filtered = omitResponseFields(result, ['groups.*.value']) as typeof result
            return filtered
        }
    ),
})

const LogsImpactSchema = () => {
    const LogsImpactCreateBody = orvalSchemas.LogsImpactCreateBody()
    return LogsImpactCreateBody
}

const logsImpact = (): ToolBase<ReturnType<typeof LogsImpactSchema>, Schemas._LogsImpactResponse> => ({
    name: 'logs-impact',
    schema: LogsImpactSchema(),
    handler: withToolHooks(
        hooks_logsImpact,
        async (context: Context, params: z.infer<ReturnType<typeof LogsImpactSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            const result = await context.api.request<Schemas._LogsImpactResponse>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/impact/`,
                body: await transformRequestBody(hooks_logsImpact, context, params, body),
            })
            return result
        }
    ),
})

const LogsPatternsSchema = () => {
    const LogsPatternsCreateBody = orvalSchemas.LogsPatternsCreateBody()
    return LogsPatternsCreateBody
}

const logsPatterns = (): ToolBase<ReturnType<typeof LogsPatternsSchema>, Schemas._LogsPatternsResponse> => ({
    name: 'logs-patterns',
    schema: LogsPatternsSchema(),
    handler: withToolHooks(
        hooks_logsPatterns,
        async (context: Context, params: z.infer<ReturnType<typeof LogsPatternsSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            const result = await context.api.request<Schemas._LogsPatternsResponse>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/patterns/`,
                body: await transformRequestBody(hooks_logsPatterns, context, params, body),
            })
            const filtered = omitResponseFields(result, [
                'patterns.*.examples',
                'patterns.*.sparkline',
                'patterns.*.count',
                'patterns.*.error_count',
                'sparkline_buckets',
            ]) as typeof result
            return filtered
        }
    ),
})

const LogsPatternsDiffSchema = () => {
    const LogsPatternsDiffCreateBody = orvalSchemas.LogsPatternsDiffCreateBody()
    return LogsPatternsDiffCreateBody
}

const logsPatternsDiff = (): ToolBase<
    ReturnType<typeof LogsPatternsDiffSchema>,
    Schemas._LogsPatternsDiffResponse
> => ({
    name: 'logs-patterns-diff',
    schema: LogsPatternsDiffSchema(),
    handler: withToolHooks(
        hooks_logsPatternsDiff,
        async (context: Context, params: z.infer<ReturnType<typeof LogsPatternsDiffSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            if (params.baselineDateRange !== undefined) {
                body['baselineDateRange'] = params.baselineDateRange
            }
            const result = await context.api.request<Schemas._LogsPatternsDiffResponse>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/patterns_diff/`,
                body: await transformRequestBody(hooks_logsPatternsDiff, context, params, body),
            })
            const filtered = omitResponseFields(result, [
                'entries.*.pattern.pattern',
                'entries.*.pattern.services',
                'entries.*.pattern.examples',
                'entries.*.pattern.sparkline',
                'entries.*.pattern.count',
                'entries.*.pattern.error_count',
            ]) as typeof result
            return filtered
        }
    ),
})

const LogsServicesCreateSchema = () => {
    const LogsServicesCreateBody = orvalSchemas.LogsServicesCreateBody()
    return LogsServicesCreateBody
}

const logsServicesCreate = (): ToolBase<
    ReturnType<typeof LogsServicesCreateSchema>,
    Schemas._LogsServicesResponse
> => ({
    name: 'logs-services-create',
    schema: LogsServicesCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsServicesCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.query !== undefined) {
            body['query'] = params.query
        }
        if (params.baselineDateRange !== undefined) {
            body['baselineDateRange'] = params.baselineDateRange
        }
        const result = await context.api.request<Schemas._LogsServicesResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/services/`,
            body,
        })
        const filtered = pickResponseFields(result, [
            'services',
            'sparkline',
            'window',
            'summary',
            'next',
        ]) as typeof result
        return filtered
    },
})

const LogsSparklineQuerySchema = () => {
    const LogsSparklineCreateBody = orvalSchemas.LogsSparklineCreateBody()
    return LogsSparklineCreateBody
}

const logsSparklineQuery = (): ToolBase<
    ReturnType<typeof LogsSparklineQuerySchema>,
    Schemas._LogsSparklineBucket[]
> => ({
    name: 'logs-sparkline-query',
    schema: LogsSparklineQuerySchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof LogsSparklineQuerySchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.query !== undefined) {
            body['query'] = params.query
        }
        const result = await context.api.request<Schemas._LogsSparklineBucket[]>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/sparkline/`,
            body,
        })
        return result
    },
})

const QueryLogsSchema = () => {
    const LogsQueryCreateBody = orvalSchemas.LogsQueryCreateBody()
    return LogsQueryCreateBody
}

const queryLogs = (): ToolBase<ReturnType<typeof QueryLogsSchema>, Schemas._LogsQueryResponse> => ({
    name: 'query-logs',
    schema: QueryLogsSchema(),
    handler: withToolHooks(
        hooks_queryLogs,
        async (context: Context, params: z.infer<ReturnType<typeof QueryLogsSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            const result = await context.api.request<Schemas._LogsQueryResponse>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/logs/query/`,
                body: await transformRequestBody(hooks_queryLogs, context, params, body),
            })
            const filtered = pickResponseFields(result, [
                'results',
                'columns',
                'hasMore',
                'nextCursor',
                'next',
            ]) as typeof result
            return filtered
        }
    ),
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'logs-alerts-create': logsAlertsCreate,
    'logs-alerts-destinations-create': logsAlertsDestinationsCreate,
    'logs-alerts-destinations-delete-create': logsAlertsDestinationsDeleteCreate,
    'logs-alerts-destroy': logsAlertsDestroy,
    'logs-alerts-events-list': logsAlertsEventsList,
    'logs-alerts-list': logsAlertsList,
    'logs-alerts-partial-update': logsAlertsPartialUpdate,
    'logs-alerts-retrieve': logsAlertsRetrieve,
    'logs-alerts-simulate-create': logsAlertsSimulateCreate,
    'logs-anomalies-scan': logsAnomaliesScan,
    'logs-anomalies-series-bands': logsAnomaliesSeriesBands,
    'logs-attribute-values-list': logsAttributeValuesList,
    'logs-attributes-list': logsAttributesList,
    'logs-context': logsContext,
    'logs-count': logsCount,
    'logs-count-ranges': logsCountRanges,
    'logs-facet-values-create': logsFacetValuesCreate,
    'logs-group-by': logsGroupBy,
    'logs-impact': logsImpact,
    'logs-patterns': logsPatterns,
    'logs-patterns-diff': logsPatternsDiff,
    'logs-services-create': logsServicesCreate,
    'logs-sparkline-query': logsSparklineQuery,
    'query-logs': queryLogs,
}
