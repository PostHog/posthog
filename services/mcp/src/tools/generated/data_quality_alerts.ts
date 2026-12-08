// AUTO-GENERATED from products/data_quality/mcp/data_quality_alerts.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/data_quality_alerts/api'
import { DataQualityAlertCreateInputSchema, DataQualityAlertSourceKindSchema } from '@/schema/tool-inputs'
import { withPostHogUrl, pickResponseFields, type WithPostHogUrl } from '@/tools/tool-utils'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const DataQualityAlertsCreateSchema = () => DataQualityAlertCreateInputSchema

const dataQualityAlertsCreate = (): ToolBase<
    ReturnType<typeof DataQualityAlertsCreateSchema>,
    Schemas.PlatformAlertConfiguration
> => ({
    name: 'data-quality-alerts-create',
    schema: DataQualityAlertsCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityAlertsCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const parsedParams = DataQualityAlertsCreateSchema().parse(params)
        const result = await context.api.request<Schemas.PlatformAlertConfiguration>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/`,
            body: parsedParams,
        })
        return result
    },
})

const DataQualityAlertsDestinationsCreateSchema = () => {
    const PlatformAlertsDestinationsCreateBody = orvalSchemas.PlatformAlertsDestinationsCreateBody()
    const PlatformAlertsDestinationsCreateParams = orvalSchemas.PlatformAlertsDestinationsCreateParams()
    return PlatformAlertsDestinationsCreateParams.omit({ project_id: true }).extend(
        PlatformAlertsDestinationsCreateBody.shape
    )
}

const dataQualityAlertsDestinationsCreate = (): ToolBase<
    ReturnType<typeof DataQualityAlertsDestinationsCreateSchema>,
    Schemas.PlatformAlertDestination
> => ({
    name: 'data-quality-alerts-destinations-create',
    schema: DataQualityAlertsDestinationsCreateSchema(),
    handler: async (
        context: Context,
        params: z.infer<ReturnType<typeof DataQualityAlertsDestinationsCreateSchema>>
    ) => {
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
        if (params.event_kinds !== undefined) {
            body['event_kinds'] = params.event_kinds
        }
        const result = await context.api.request<Schemas.PlatformAlertDestination>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/${encodeURIComponent(String(params.id))}/destinations/`,
            body,
        })
        return result
    },
})

const DataQualityAlertsListSchema = () => {
    const PlatformAlertsListQueryParams = orvalSchemas.PlatformAlertsListQueryParams()
    return PlatformAlertsListQueryParams.omit({ created_by: true, legacy_configuration_id: true }).extend({
        source_kind: DataQualityAlertSourceKindSchema,
    })
}

const dataQualityAlertsList = (): ToolBase<
    ReturnType<typeof DataQualityAlertsListSchema>,
    WithPostHogUrl<Schemas.PaginatedPlatformAlertConfigurationList>
> => ({
    name: 'data-quality-alerts-list',
    schema: DataQualityAlertsListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityAlertsListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.PaginatedPlatformAlertConfigurationList>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/`,
            query: {
                limit: params.limit,
                offset: params.offset,
                source_kind: params.source_kind,
            },
        })
        const filtered = {
            ...result,
            results: (result.results ?? []).map((item: any) =>
                pickResponseFields(item, [
                    'id',
                    'name',
                    'enabled',
                    'source_kind',
                    'source_config',
                    'cooldown_minutes',
                    'destination_types',
                ])
            ),
        } as typeof result
        return await withPostHogUrl(context, filtered, '/')
    },
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'data-quality-alerts-create': dataQualityAlertsCreate,
    'data-quality-alerts-destinations-create': dataQualityAlertsDestinationsCreate,
    'data-quality-alerts-list': dataQualityAlertsList,
}
