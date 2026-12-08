// AUTO-GENERATED from products/data_quality/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/data_quality/api'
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

const DataQualityCheckCreateSchema = () => {
    const DataQualityChecksCreateBody = orvalSchemas.DataQualityChecksCreateBody()
    return DataQualityChecksCreateBody
}

const dataQualityCheckCreate = (): ToolBase<
    ReturnType<typeof DataQualityCheckCreateSchema>,
    Schemas.DataQualityCheckCreate
> => ({
    name: 'data-quality-check-create',
    schema: DataQualityCheckCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityCheckCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.name !== undefined) {
            body['name'] = params.name
        }
        if (params.description !== undefined) {
            body['description'] = params.description
        }
        if (params.subject_type !== undefined) {
            body['subject_type'] = params.subject_type
        }
        if (params.subject_uuid !== undefined) {
            body['subject_uuid'] = params.subject_uuid
        }
        if (params.column_name !== undefined) {
            body['column_name'] = params.column_name
        }
        if (params.check_type !== undefined) {
            body['check_type'] = params.check_type
        }
        if (params.config !== undefined) {
            body['config'] = params.config
        }
        if (params.severity !== undefined) {
            body['severity'] = params.severity
        }
        if (params.enabled !== undefined) {
            body['enabled'] = params.enabled
        }
        if (params.tags !== undefined) {
            body['tags'] = params.tags
        }
        if (params.created_source !== undefined) {
            body['created_source'] = params.created_source
        }
        if (params.ai_model !== undefined) {
            body['ai_model'] = params.ai_model
        }
        if (params.confidence !== undefined) {
            body['confidence'] = params.confidence
        }
        if (params.reasoning !== undefined) {
            body['reasoning'] = params.reasoning
        }
        body['created_source'] = 'ai_generated'
        const result = await context.api.request<Schemas.DataQualityCheckCreate>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_checks/`,
            body,
        })
        return result
    },
})

const DataQualityCheckDeleteSchema = () => {
    const DataQualityChecksDestroyParams = orvalSchemas.DataQualityChecksDestroyParams()
    return DataQualityChecksDestroyParams.omit({ project_id: true })
}

const dataQualityCheckDelete = (): ToolBase<ReturnType<typeof DataQualityCheckDeleteSchema>, unknown> => ({
    name: 'data-quality-check-delete',
    schema: DataQualityCheckDeleteSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityCheckDeleteSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<unknown>({
            method: 'DELETE',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_checks/${encodeURIComponent(String(params.id))}/`,
        })
        return result
    },
})

const DataQualityCheckResultsSchema = () => {
    const DataQualityChecksRunsListParams = orvalSchemas.DataQualityChecksRunsListParams()
    return DataQualityChecksRunsListParams.omit({ project_id: true })
}

const dataQualityCheckResults = (): ToolBase<
    ReturnType<typeof DataQualityCheckResultsSchema>,
    Schemas.DataQualityCheckRun[]
> => ({
    name: 'data-quality-check-results',
    schema: DataQualityCheckResultsSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityCheckResultsSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.DataQualityCheckRun[]>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_checks/${encodeURIComponent(String(params.id))}/runs/`,
        })
        return result
    },
})

const DataQualityCheckRunSchema = () => {
    const DataQualityChecksRunCreateParams = orvalSchemas.DataQualityChecksRunCreateParams()
    return DataQualityChecksRunCreateParams.omit({ project_id: true })
}

const dataQualityCheckRun = (): ToolBase<
    ReturnType<typeof DataQualityCheckRunSchema>,
    Schemas.DataQualitySuiteRun
> => ({
    name: 'data-quality-check-run',
    schema: DataQualityCheckRunSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityCheckRunSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.DataQualitySuiteRun>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_checks/${encodeURIComponent(String(params.id))}/run/`,
        })
        return result
    },
})

const DataQualityCheckScheduleSchema = () => {
    const DataQualityChecksSchedulePartialUpdateBody = orvalSchemas.DataQualityChecksSchedulePartialUpdateBody()
    return DataQualityChecksSchedulePartialUpdateBody.extend({
        subject_type: DataQualityChecksSchedulePartialUpdateBody.shape['subject_type'].nonoptional(),
        subject_uuid: DataQualityChecksSchedulePartialUpdateBody.shape['subject_uuid'].nonoptional(),
    })
}

const dataQualityCheckSchedule = (): ToolBase<
    ReturnType<typeof DataQualityCheckScheduleSchema>,
    Schemas.DataQualityCheckSchedule
> => ({
    name: 'data-quality-check-schedule',
    schema: DataQualityCheckScheduleSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityCheckScheduleSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.subject_type !== undefined) {
            body['subject_type'] = params.subject_type
        }
        if (params.subject_uuid !== undefined) {
            body['subject_uuid'] = params.subject_uuid
        }
        if (params.interval !== undefined) {
            body['interval'] = params.interval
        }
        if (params.enabled !== undefined) {
            body['enabled'] = params.enabled
        }
        const result = await context.api.request<Schemas.DataQualityCheckSchedule>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_checks/schedule/`,
            body,
        })
        return result
    },
})

const DataQualityCheckTypesSchema = () => {
    const DataQualityChecksCheckTypesListQueryParams = orvalSchemas.DataQualityChecksCheckTypesListQueryParams()
    return DataQualityChecksCheckTypesListQueryParams
}

const dataQualityCheckTypes = (): ToolBase<
    ReturnType<typeof DataQualityCheckTypesSchema>,
    Schemas.DataQualityCheckType[]
> => ({
    name: 'data-quality-check-types',
    schema: DataQualityCheckTypesSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityCheckTypesSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.DataQualityCheckType[]>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_checks/check_types/`,
            query: {
                subject_type: params.subject_type,
            },
        })
        return result
    },
})

const DataQualityCheckUpdateSchema = () => {
    const DataQualityChecksPartialUpdateBody = orvalSchemas.DataQualityChecksPartialUpdateBody()
    const DataQualityChecksPartialUpdateParams = orvalSchemas.DataQualityChecksPartialUpdateParams()
    return DataQualityChecksPartialUpdateParams.omit({ project_id: true }).extend(
        DataQualityChecksPartialUpdateBody.shape
    )
}

const dataQualityCheckUpdate = (): ToolBase<
    ReturnType<typeof DataQualityCheckUpdateSchema>,
    Schemas.DataQualityCheck
> => ({
    name: 'data-quality-check-update',
    schema: DataQualityCheckUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityCheckUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.name !== undefined) {
            body['name'] = params.name
        }
        if (params.description !== undefined) {
            body['description'] = params.description
        }
        if (params.column_name !== undefined) {
            body['column_name'] = params.column_name
        }
        if (params.check_type !== undefined) {
            body['check_type'] = params.check_type
        }
        if (params.config !== undefined) {
            body['config'] = params.config
        }
        if (params.severity !== undefined) {
            body['severity'] = params.severity
        }
        if (params.enabled !== undefined) {
            body['enabled'] = params.enabled
        }
        if (params.tags !== undefined) {
            body['tags'] = params.tags
        }
        if (params.created_source !== undefined) {
            body['created_source'] = params.created_source
        }
        if (params.ai_model !== undefined) {
            body['ai_model'] = params.ai_model
        }
        if (params.confidence !== undefined) {
            body['confidence'] = params.confidence
        }
        if (params.reasoning !== undefined) {
            body['reasoning'] = params.reasoning
        }
        const result = await context.api.request<Schemas.DataQualityCheck>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_checks/${encodeURIComponent(String(params.id))}/`,
            body,
        })
        return result
    },
})

const DataQualityRunSchema = () => {
    const DataQualityRunsCreateBody = orvalSchemas.DataQualityRunsCreateBody()
    return DataQualityRunsCreateBody
}

const dataQualityRun = (): ToolBase<ReturnType<typeof DataQualityRunSchema>, Schemas.DataQualitySuiteRun> => ({
    name: 'data-quality-run',
    schema: DataQualityRunSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualityRunSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.check_ids !== undefined) {
            body['check_ids'] = params.check_ids
        }
        if (params.subject_type !== undefined) {
            body['subject_type'] = params.subject_type
        }
        if (params.subject_uuid !== undefined) {
            body['subject_uuid'] = params.subject_uuid
        }
        const result = await context.api.request<Schemas.DataQualitySuiteRun>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_runs/`,
            body,
        })
        return result
    },
})

const DataQualitySubjectsSchema = () => {
    const DataQualityChecksSubjectsListQueryParams = orvalSchemas.DataQualityChecksSubjectsListQueryParams()
    return DataQualityChecksSubjectsListQueryParams.extend({
        limit: DataQualityChecksSubjectsListQueryParams.shape['limit'].default(20).optional(),
    })
}

const dataQualitySubjects = (): ToolBase<
    ReturnType<typeof DataQualitySubjectsSchema>,
    Schemas.DataQualitySubject[]
> => ({
    name: 'data-quality-subjects',
    schema: DataQualitySubjectsSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataQualitySubjectsSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.DataQualitySubject[]>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/data_quality_checks/subjects/`,
            query: {
                include_columns: params.include_columns,
                limit: params.limit,
                offset: params.offset,
                search: params.search,
                subject_type: params.subject_type,
            },
        })
        return result
    },
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'data-quality-alerts-create': dataQualityAlertsCreate,
    'data-quality-alerts-destinations-create': dataQualityAlertsDestinationsCreate,
    'data-quality-alerts-list': dataQualityAlertsList,
    'data-quality-check-create': dataQualityCheckCreate,
    'data-quality-check-delete': dataQualityCheckDelete,
    'data-quality-check-results': dataQualityCheckResults,
    'data-quality-check-run': dataQualityCheckRun,
    'data-quality-check-schedule': dataQualityCheckSchedule,
    'data-quality-check-types': dataQualityCheckTypes,
    'data-quality-check-update': dataQualityCheckUpdate,
    'data-quality-run': dataQualityRun,
    'data-quality-subjects': dataQualitySubjects,
}
