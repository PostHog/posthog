// AUTO-GENERATED from products/data_modeling/mcp/data_modeling_alerts.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/data_modeling_alerts/api'
import {
    DataModelingPlatformAlertCreateInputSchema,
    DataModelingPlatformAlertDestinationCreateSchema,
    DataModelingPlatformAlertDestinationDeleteSchema,
    DataModelingPlatformAlertIdInputSchema,
    DataModelingPlatformAlertSourceKindSchema,
    DataModelingPlatformAlertUpdateInputSchema,
} from '@/schema/tool-inputs'
import hooks_dataModelingAlertsDelete from '@/tools/dataModeling/platformAlertHooks'
import hooks_dataModelingAlertsDestinationsCreate from '@/tools/dataModeling/platformAlertHooks'
import hooks_dataModelingAlertsDestinationsDelete from '@/tools/dataModeling/platformAlertHooks'
import hooks_dataModelingAlertsDestinationsList from '@/tools/dataModeling/platformAlertHooks'
import hooks_dataModelingAlertsPartialUpdate from '@/tools/dataModeling/platformAlertHooks'
import hooks_dataModelingAlertsRetrieve from '@/tools/dataModeling/platformAlertReadHooks'
import { withToolHooks } from '@/tools/tool-hooks'
import { withPostHogUrl, pickResponseFields, type WithPostHogUrl } from '@/tools/tool-utils'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const DataModelingAlertsCreateSchema = () => DataModelingPlatformAlertCreateInputSchema

const dataModelingAlertsCreate = (): ToolBase<
    ReturnType<typeof DataModelingAlertsCreateSchema>,
    Schemas.PlatformAlertConfiguration
> => ({
    name: 'data-modeling-alerts-create',
    schema: DataModelingAlertsCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataModelingAlertsCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const parsedParams = DataModelingAlertsCreateSchema().parse(params)
        const result = await context.api.request<Schemas.PlatformAlertConfiguration>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/`,
            body: parsedParams,
        })
        return result
    },
})

const DataModelingAlertsDeleteSchema = () => DataModelingPlatformAlertIdInputSchema

const dataModelingAlertsDelete = (): ToolBase<ReturnType<typeof DataModelingAlertsDeleteSchema>, unknown> => ({
    name: 'data-modeling-alerts-delete',
    schema: DataModelingAlertsDeleteSchema(),
    handler: withToolHooks(
        hooks_dataModelingAlertsDelete,
        async (context: Context, params: z.infer<ReturnType<typeof DataModelingAlertsDeleteSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = DataModelingAlertsDeleteSchema().parse(params)
            const { id, ...query } = parsedParams
            const result = await context.api.request<unknown>({
                method: 'DELETE',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/${encodeURIComponent(String(id))}/`,
                query,
            })
            return result
        }
    ),
})

const DataModelingAlertsDestinationsCreateSchema = () => DataModelingPlatformAlertDestinationCreateSchema

const dataModelingAlertsDestinationsCreate = (): ToolBase<
    ReturnType<typeof DataModelingAlertsDestinationsCreateSchema>,
    Schemas.PlatformAlertDestination
> => ({
    name: 'data-modeling-alerts-destinations-create',
    schema: DataModelingAlertsDestinationsCreateSchema(),
    handler: withToolHooks(
        hooks_dataModelingAlertsDestinationsCreate,
        async (context: Context, params: z.infer<ReturnType<typeof DataModelingAlertsDestinationsCreateSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = DataModelingAlertsDestinationsCreateSchema().parse(params)
            const { id, ...body } = parsedParams
            const result = await context.api.request<Schemas.PlatformAlertDestination>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/${encodeURIComponent(String(id))}/destinations/`,
                body,
            })
            return result
        }
    ),
})

const DataModelingAlertsDestinationsDeleteSchema = () => DataModelingPlatformAlertDestinationDeleteSchema

const dataModelingAlertsDestinationsDelete = (): ToolBase<
    ReturnType<typeof DataModelingAlertsDestinationsDeleteSchema>,
    unknown
> => ({
    name: 'data-modeling-alerts-destinations-delete',
    schema: DataModelingAlertsDestinationsDeleteSchema(),
    handler: withToolHooks(
        hooks_dataModelingAlertsDestinationsDelete,
        async (context: Context, params: z.infer<ReturnType<typeof DataModelingAlertsDestinationsDeleteSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = DataModelingAlertsDestinationsDeleteSchema().parse(params)
            const { id, ...body } = parsedParams
            const result = await context.api.request<unknown>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/${encodeURIComponent(String(id))}/destinations/delete/`,
                body,
            })
            return result
        }
    ),
})

const DataModelingAlertsDestinationsListSchema = () => DataModelingPlatformAlertIdInputSchema

const dataModelingAlertsDestinationsList = (): ToolBase<
    ReturnType<typeof DataModelingAlertsDestinationsListSchema>,
    Schemas.PlatformAlertDestination[]
> => ({
    name: 'data-modeling-alerts-destinations-list',
    schema: DataModelingAlertsDestinationsListSchema(),
    handler: withToolHooks(
        hooks_dataModelingAlertsDestinationsList,
        async (context: Context, params: z.infer<ReturnType<typeof DataModelingAlertsDestinationsListSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = DataModelingAlertsDestinationsListSchema().parse(params)
            const { id, ...query } = parsedParams
            const result = await context.api.request<Schemas.PlatformAlertDestination[]>({
                method: 'GET',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/${encodeURIComponent(String(id))}/destinations/`,
                query,
            })
            return result
        }
    ),
})

const DataModelingAlertsListSchema = () => {
    const PlatformAlertsListQueryParams = orvalSchemas.PlatformAlertsListQueryParams()
    return PlatformAlertsListQueryParams.omit({ created_by: true, legacy_configuration_id: true }).extend({
        source_kind: DataModelingPlatformAlertSourceKindSchema,
    })
}

const dataModelingAlertsList = (): ToolBase<
    ReturnType<typeof DataModelingAlertsListSchema>,
    WithPostHogUrl<Schemas.PaginatedPlatformAlertConfigurationList>
> => ({
    name: 'data-modeling-alerts-list',
    schema: DataModelingAlertsListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof DataModelingAlertsListSchema>>) => {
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
                    'grouping',
                    'cooldown_minutes',
                    'destination_types',
                ])
            ),
        } as typeof result
        return await withPostHogUrl(context, filtered, '/models')
    },
})

const DataModelingAlertsPartialUpdateSchema = () => DataModelingPlatformAlertUpdateInputSchema

const dataModelingAlertsPartialUpdate = (): ToolBase<
    ReturnType<typeof DataModelingAlertsPartialUpdateSchema>,
    Schemas.PlatformAlertConfiguration
> => ({
    name: 'data-modeling-alerts-partial-update',
    schema: DataModelingAlertsPartialUpdateSchema(),
    handler: withToolHooks(
        hooks_dataModelingAlertsPartialUpdate,
        async (context: Context, params: z.infer<ReturnType<typeof DataModelingAlertsPartialUpdateSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = DataModelingAlertsPartialUpdateSchema().parse(params)
            const { id, ...body } = parsedParams
            const result = await context.api.request<Schemas.PlatformAlertConfiguration>({
                method: 'PATCH',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/${encodeURIComponent(String(id))}/`,
                body,
            })
            return result
        }
    ),
})

const DataModelingAlertsRetrieveSchema = () => DataModelingPlatformAlertIdInputSchema

const dataModelingAlertsRetrieve = (): ToolBase<
    ReturnType<typeof DataModelingAlertsRetrieveSchema>,
    Schemas.PlatformAlertConfiguration
> => ({
    name: 'data-modeling-alerts-retrieve',
    schema: DataModelingAlertsRetrieveSchema(),
    handler: withToolHooks(
        hooks_dataModelingAlertsRetrieve,
        async (context: Context, params: z.infer<ReturnType<typeof DataModelingAlertsRetrieveSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = DataModelingAlertsRetrieveSchema().parse(params)
            const { id, ...query } = parsedParams
            const result = await context.api.request<Schemas.PlatformAlertConfiguration>({
                method: 'GET',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/${encodeURIComponent(String(id))}/`,
                query,
            })
            return result
        }
    ),
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'data-modeling-alerts-create': dataModelingAlertsCreate,
    'data-modeling-alerts-delete': dataModelingAlertsDelete,
    'data-modeling-alerts-destinations-create': dataModelingAlertsDestinationsCreate,
    'data-modeling-alerts-destinations-delete': dataModelingAlertsDestinationsDelete,
    'data-modeling-alerts-destinations-list': dataModelingAlertsDestinationsList,
    'data-modeling-alerts-list': dataModelingAlertsList,
    'data-modeling-alerts-partial-update': dataModelingAlertsPartialUpdate,
    'data-modeling-alerts-retrieve': dataModelingAlertsRetrieve,
}
