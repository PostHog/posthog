// AUTO-GENERATED from products/error_tracking/mcp/platform_alerts.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/platform_alerts/api'
import {
    ErrorTrackingPlatformAlertCreateInputSchema,
    ErrorTrackingPlatformAlertDestinationCreateSchema,
    ErrorTrackingPlatformAlertDestinationDeleteSchema,
    ErrorTrackingPlatformAlertIdInputSchema,
    ErrorTrackingPlatformAlertSourceKindSchema,
    ErrorTrackingPlatformAlertUpdateInputSchema,
} from '@/schema/tool-inputs'
import hooks_errorTrackingPlatformAlertsDelete from '@/tools/errorTracking/platformAlertHooks'
import hooks_errorTrackingPlatformAlertsDestinationsCreate from '@/tools/errorTracking/platformAlertHooks'
import hooks_errorTrackingPlatformAlertsDestinationsDelete from '@/tools/errorTracking/platformAlertHooks'
import hooks_errorTrackingPlatformAlertsDestinationsList from '@/tools/errorTracking/platformAlertHooks'
import hooks_errorTrackingPlatformAlertsPartialUpdate from '@/tools/errorTracking/platformAlertHooks'
import hooks_errorTrackingPlatformAlertsRetrieve from '@/tools/errorTracking/platformAlertReadHooks'
import { withToolHooks } from '@/tools/tool-hooks'
import { withPostHogUrl, pickResponseFields, type WithPostHogUrl } from '@/tools/tool-utils'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const ErrorTrackingPlatformAlertsCreateSchema = () => ErrorTrackingPlatformAlertCreateInputSchema

const errorTrackingPlatformAlertsCreate = (): ToolBase<
    ReturnType<typeof ErrorTrackingPlatformAlertsCreateSchema>,
    Schemas.PlatformAlertConfiguration
> => ({
    name: 'error-tracking-platform-alerts-create',
    schema: ErrorTrackingPlatformAlertsCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ErrorTrackingPlatformAlertsCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const parsedParams = ErrorTrackingPlatformAlertsCreateSchema().parse(params)
        const result = await context.api.request<Schemas.PlatformAlertConfiguration>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/`,
            body: parsedParams,
        })
        return result
    },
})

const ErrorTrackingPlatformAlertsDeleteSchema = () => ErrorTrackingPlatformAlertIdInputSchema

const errorTrackingPlatformAlertsDelete = (): ToolBase<
    ReturnType<typeof ErrorTrackingPlatformAlertsDeleteSchema>,
    unknown
> => ({
    name: 'error-tracking-platform-alerts-delete',
    schema: ErrorTrackingPlatformAlertsDeleteSchema(),
    handler: withToolHooks(
        hooks_errorTrackingPlatformAlertsDelete,
        async (context: Context, params: z.infer<ReturnType<typeof ErrorTrackingPlatformAlertsDeleteSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = ErrorTrackingPlatformAlertsDeleteSchema().parse(params)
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

const ErrorTrackingPlatformAlertsDestinationsCreateSchema = () => ErrorTrackingPlatformAlertDestinationCreateSchema

const errorTrackingPlatformAlertsDestinationsCreate = (): ToolBase<
    ReturnType<typeof ErrorTrackingPlatformAlertsDestinationsCreateSchema>,
    Schemas.PlatformAlertDestination
> => ({
    name: 'error-tracking-platform-alerts-destinations-create',
    schema: ErrorTrackingPlatformAlertsDestinationsCreateSchema(),
    handler: withToolHooks(
        hooks_errorTrackingPlatformAlertsDestinationsCreate,
        async (
            context: Context,
            params: z.infer<ReturnType<typeof ErrorTrackingPlatformAlertsDestinationsCreateSchema>>
        ) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = ErrorTrackingPlatformAlertsDestinationsCreateSchema().parse(params)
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

const ErrorTrackingPlatformAlertsDestinationsDeleteSchema = () => ErrorTrackingPlatformAlertDestinationDeleteSchema

const errorTrackingPlatformAlertsDestinationsDelete = (): ToolBase<
    ReturnType<typeof ErrorTrackingPlatformAlertsDestinationsDeleteSchema>,
    unknown
> => ({
    name: 'error-tracking-platform-alerts-destinations-delete',
    schema: ErrorTrackingPlatformAlertsDestinationsDeleteSchema(),
    handler: withToolHooks(
        hooks_errorTrackingPlatformAlertsDestinationsDelete,
        async (
            context: Context,
            params: z.infer<ReturnType<typeof ErrorTrackingPlatformAlertsDestinationsDeleteSchema>>
        ) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = ErrorTrackingPlatformAlertsDestinationsDeleteSchema().parse(params)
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

const ErrorTrackingPlatformAlertsDestinationsListSchema = () => ErrorTrackingPlatformAlertIdInputSchema

const errorTrackingPlatformAlertsDestinationsList = (): ToolBase<
    ReturnType<typeof ErrorTrackingPlatformAlertsDestinationsListSchema>,
    Schemas.PlatformAlertDestination[]
> => ({
    name: 'error-tracking-platform-alerts-destinations-list',
    schema: ErrorTrackingPlatformAlertsDestinationsListSchema(),
    handler: withToolHooks(
        hooks_errorTrackingPlatformAlertsDestinationsList,
        async (
            context: Context,
            params: z.infer<ReturnType<typeof ErrorTrackingPlatformAlertsDestinationsListSchema>>
        ) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = ErrorTrackingPlatformAlertsDestinationsListSchema().parse(params)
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

const ErrorTrackingPlatformAlertsListSchema = () => {
    const PlatformAlertsListQueryParams = orvalSchemas.PlatformAlertsListQueryParams()
    return PlatformAlertsListQueryParams.omit({ created_by: true, legacy_configuration_id: true, status: true }).extend(
        { source_kind: ErrorTrackingPlatformAlertSourceKindSchema }
    )
}

const errorTrackingPlatformAlertsList = (): ToolBase<
    ReturnType<typeof ErrorTrackingPlatformAlertsListSchema>,
    WithPostHogUrl<Schemas.PaginatedPlatformAlertConfigurationList>
> => ({
    name: 'error-tracking-platform-alerts-list',
    schema: ErrorTrackingPlatformAlertsListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ErrorTrackingPlatformAlertsListSchema>>) => {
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
        return await withPostHogUrl(context, filtered, '/error-tracking')
    },
})

const ErrorTrackingPlatformAlertsPartialUpdateSchema = () => ErrorTrackingPlatformAlertUpdateInputSchema

const errorTrackingPlatformAlertsPartialUpdate = (): ToolBase<
    ReturnType<typeof ErrorTrackingPlatformAlertsPartialUpdateSchema>,
    Schemas.PlatformAlertConfiguration
> => ({
    name: 'error-tracking-platform-alerts-partial-update',
    schema: ErrorTrackingPlatformAlertsPartialUpdateSchema(),
    handler: withToolHooks(
        hooks_errorTrackingPlatformAlertsPartialUpdate,
        async (
            context: Context,
            params: z.infer<ReturnType<typeof ErrorTrackingPlatformAlertsPartialUpdateSchema>>
        ) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = ErrorTrackingPlatformAlertsPartialUpdateSchema().parse(params)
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

const ErrorTrackingPlatformAlertsRetrieveSchema = () => ErrorTrackingPlatformAlertIdInputSchema

const errorTrackingPlatformAlertsRetrieve = (): ToolBase<
    ReturnType<typeof ErrorTrackingPlatformAlertsRetrieveSchema>,
    Schemas.PlatformAlertConfiguration
> => ({
    name: 'error-tracking-platform-alerts-retrieve',
    schema: ErrorTrackingPlatformAlertsRetrieveSchema(),
    handler: withToolHooks(
        hooks_errorTrackingPlatformAlertsRetrieve,
        async (context: Context, params: z.infer<ReturnType<typeof ErrorTrackingPlatformAlertsRetrieveSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const parsedParams = ErrorTrackingPlatformAlertsRetrieveSchema().parse(params)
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
    'error-tracking-platform-alerts-create': errorTrackingPlatformAlertsCreate,
    'error-tracking-platform-alerts-delete': errorTrackingPlatformAlertsDelete,
    'error-tracking-platform-alerts-destinations-create': errorTrackingPlatformAlertsDestinationsCreate,
    'error-tracking-platform-alerts-destinations-delete': errorTrackingPlatformAlertsDestinationsDelete,
    'error-tracking-platform-alerts-destinations-list': errorTrackingPlatformAlertsDestinationsList,
    'error-tracking-platform-alerts-list': errorTrackingPlatformAlertsList,
    'error-tracking-platform-alerts-partial-update': errorTrackingPlatformAlertsPartialUpdate,
    'error-tracking-platform-alerts-retrieve': errorTrackingPlatformAlertsRetrieve,
}
