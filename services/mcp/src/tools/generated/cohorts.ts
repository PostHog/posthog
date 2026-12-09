// AUTO-GENERATED from products/cohorts/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/cohorts/api'
import { withUiApp } from '@/resources/ui-apps'
import { castStringToInt } from '@/tools/cast-helpers'
import { getConfirmedActionRuntime } from '@/tools/confirmed-action-registry'
import {
    executeConfirmedAction,
    prepareConfirmedAction,
    type PrepareConfirmedActionResult,
} from '@/tools/confirmed-action-runtime'
import { withPostHogUrl, pickResponseFields, omitResponseFields, type WithPostHogUrl } from '@/tools/tool-utils'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const CohortsAddPersonsToStaticCohortPartialUpdateSchema = () => {
    const CohortsAddPersonsToStaticCohortPartialUpdateBody =
        orvalSchemas.CohortsAddPersonsToStaticCohortPartialUpdateBody()
    const CohortsAddPersonsToStaticCohortPartialUpdateParams =
        orvalSchemas.CohortsAddPersonsToStaticCohortPartialUpdateParams()
    return CohortsAddPersonsToStaticCohortPartialUpdateParams.omit({ project_id: true }).extend(
        CohortsAddPersonsToStaticCohortPartialUpdateBody.shape
    )
}

const cohortsAddPersonsToStaticCohortPartialUpdate = (): ToolBase<
    ReturnType<typeof CohortsAddPersonsToStaticCohortPartialUpdateSchema>,
    unknown
> => ({
    name: 'cohorts-add-persons-to-static-cohort-partial-update',
    schema: CohortsAddPersonsToStaticCohortPartialUpdateSchema(),
    handler: async (
        context: Context,
        params: z.infer<ReturnType<typeof CohortsAddPersonsToStaticCohortPartialUpdateSchema>>
    ) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.person_ids !== undefined) {
            body['person_ids'] = params.person_ids
        }
        const result = await context.api.request<unknown>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/cohorts/${encodeURIComponent(String(params.id))}/add_persons_to_static_cohort/`,
            body,
        })
        return result
    },
})

const CohortsCreateSchema = () => {
    const CohortsCreateBody = orvalSchemas.CohortsCreateBody()
    return CohortsCreateBody.omit({ _create_in_folder: true, _create_static_person_ids: true })
}

const cohortsCreate = (): ToolBase<ReturnType<typeof CohortsCreateSchema>, WithPostHogUrl<Schemas.Cohort>> =>
    withUiApp('cohort', {
        name: 'cohorts-create',
        schema: CohortsCreateSchema(),
        handler: async (context: Context, params: z.infer<ReturnType<typeof CohortsCreateSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.name !== undefined) {
                body['name'] = params.name
            }
            if (params.description !== undefined) {
                body['description'] = params.description
            }
            if (params.filters !== undefined) {
                body['filters'] = params.filters
            }
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            if (params.is_static !== undefined) {
                body['is_static'] = params.is_static
            }
            if (params.cohort_type !== undefined) {
                body['cohort_type'] = params.cohort_type
            }
            const result = await context.api.request<Schemas.Cohort>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/cohorts/`,
                body,
            })
            return await withPostHogUrl(context, result, `/cohorts/${result.id}`)
        },
    })

const CohortsListSchema = () => {
    const CohortsListQueryParams = orvalSchemas.CohortsListQueryParams()
    return CohortsListQueryParams.extend({
        limit: z.preprocess(castStringToInt, CohortsListQueryParams.shape['limit']).optional(),
        offset: z.preprocess(castStringToInt, CohortsListQueryParams.shape['offset']).optional(),
        search: CohortsListQueryParams.shape['search'].describe(
            'Find cohorts by name. Fuzzy trigram match (tolerates typos and partial words), exact matches ordered first.'
        ),
        hide_behavioral_cohorts: CohortsListQueryParams.shape['hide_behavioral_cohorts'].describe(
            'Set true to exclude behavioral (event-based) cohorts — not usable in batch workflow audiences.'
        ),
    })
}

const cohortsList = (): ToolBase<ReturnType<typeof CohortsListSchema>, WithPostHogUrl<Schemas.PaginatedCohortList>> =>
    withUiApp('cohort-list', {
        name: 'cohorts-list',
        schema: CohortsListSchema(),
        handler: async (context: Context, params: z.infer<ReturnType<typeof CohortsListSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const result = await context.api.request<Schemas.PaginatedCohortList>({
                method: 'GET',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/cohorts/`,
                query: {
                    basic: params.basic,
                    created_by_id: params.created_by_id,
                    hide_behavioral_cohorts: params.hide_behavioral_cohorts,
                    limit: params.limit,
                    offset: params.offset,
                    search: params.search,
                    type: params.type,
                },
            })
            const filtered = {
                ...result,
                results: (result.results ?? []).map((item: any) =>
                    pickResponseFields(item, [
                        'id',
                        'name',
                        'description',
                        'count',
                        'is_static',
                        'created_at',
                        'realtime_enabled',
                        'realtime.state',
                        'realtime.reason',
                    ])
                ),
            } as typeof result
            return await withPostHogUrl(
                context,
                {
                    ...filtered,
                    results: await Promise.all(
                        (filtered.results ?? []).map((item) => withPostHogUrl(context, item, `/cohorts/${item.id}`))
                    ),
                },
                '/cohorts'
            )
        },
    })

const CohortsPartialUpdateSchema = () => {
    const CohortsPartialUpdateBody = orvalSchemas.CohortsPartialUpdateBody()
    const CohortsPartialUpdateParams = orvalSchemas.CohortsPartialUpdateParams()
    return CohortsPartialUpdateParams.omit({ project_id: true })
        .extend(CohortsPartialUpdateBody.omit({ _create_in_folder: true, _create_static_person_ids: true }).shape)
        .extend({ id: z.preprocess(castStringToInt, CohortsPartialUpdateParams.shape['id']) })
}

const cohortsPartialUpdate = (): ToolBase<
    ReturnType<typeof CohortsPartialUpdateSchema>,
    WithPostHogUrl<Schemas.Cohort>
> =>
    withUiApp('cohort', {
        name: 'cohorts-partial-update',
        schema: CohortsPartialUpdateSchema(),
        handler: async (context: Context, params: z.infer<ReturnType<typeof CohortsPartialUpdateSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.name !== undefined) {
                body['name'] = params.name
            }
            if (params.description !== undefined) {
                body['description'] = params.description
            }
            if (params.deleted !== undefined) {
                body['deleted'] = params.deleted
            }
            if (params.filters !== undefined) {
                body['filters'] = params.filters
            }
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            if (params.is_static !== undefined) {
                body['is_static'] = params.is_static
            }
            if (params.cohort_type !== undefined) {
                body['cohort_type'] = params.cohort_type
            }
            const result = await context.api.request<Schemas.Cohort>({
                method: 'PATCH',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/cohorts/${encodeURIComponent(String(params.id))}/`,
                body,
            })
            return await withPostHogUrl(context, result, `/cohorts/${result.id}`)
        },
    })

const CohortsRealtimeJoinSchema = () => z.object({})

const CohortsRealtimeJoinSchemaExecute = z.strictObject({
    confirmation_hash: z
        .string()
        .describe('The confirmation_hash returned by the matching -prepare tool. Pass it back verbatim.'),
    confirmation: z.string().describe('The literal string "confirm", typed by the user in chat. Required to proceed.'),
})

const cohortsRealtimeJoinPrepare = (): ToolBase<
    ReturnType<typeof CohortsRealtimeJoinSchema>,
    PrepareConfirmedActionResult
> => ({
    name: 'cohorts-realtime-join-prepare',
    schema: CohortsRealtimeJoinSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof CohortsRealtimeJoinSchema>>) => {
        const __runtime = getConfirmedActionRuntime()
        const __scopeProjectId = await context.stateManager.getProjectId()
        return await prepareConfirmedAction(context, {
            args: params,
            purpose: 'cohorts-realtime-join',
            inputSchema: CohortsRealtimeJoinSchema(),
            actionLabel: 'join the real-time cohorts beta',
            messageTemplate:
                "About to join this project to the real-time cohorts beta. Every member of the project gets real-time cohorts, and the join can't be undone. Reply 'confirm' to proceed.\n",
            codec: __runtime.codec,
            stash: __runtime.stash,
            boundScope: { projectId: String(__scopeProjectId) },
        })
    },
})

const cohortsRealtimeJoinExecute = (): ToolBase<
    typeof CohortsRealtimeJoinSchemaExecute,
    Schemas.RealtimeCohortsJoinState
> => ({
    name: 'cohorts-realtime-join-execute',
    schema: CohortsRealtimeJoinSchemaExecute,
    handler: async (context: Context, confirmationParams: z.infer<typeof CohortsRealtimeJoinSchemaExecute>) => {
        const __runtime = getConfirmedActionRuntime()
        const __scopeProjectId = await context.stateManager.getProjectId()
        const __guard = await executeConfirmedAction<z.infer<ReturnType<typeof CohortsRealtimeJoinSchema>>>(context, {
            incomingArgs: confirmationParams,
            purpose: 'cohorts-realtime-join',
            inputSchema: CohortsRealtimeJoinSchema(),
            codec: __runtime.codec,
            stash: __runtime.stash,
            expectedScope: { projectId: String(__scopeProjectId) },
        })
        if (!__guard.ok) {
            return __guard.result as never
        }
        const projectId = __scopeProjectId
        const result = await context.api.request<Schemas.RealtimeCohortsJoinState>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/realtime_cohorts/join/`,
        })
        return result
    },
})

const CohortsReplaceStaticMembersSchema = () => {
    const CohortsPartialUpdateBody = orvalSchemas.CohortsPartialUpdateBody()
    const CohortsPartialUpdateParams = orvalSchemas.CohortsPartialUpdateParams()
    return CohortsPartialUpdateParams.omit({ project_id: true })
        .extend(
            CohortsPartialUpdateBody.omit({
                name: true,
                description: true,
                deleted: true,
                filters: true,
                is_static: true,
                cohort_type: true,
                _create_in_folder: true,
                _create_static_person_ids: true,
            }).shape
        )
        .extend({ id: z.preprocess(castStringToInt, CohortsPartialUpdateParams.shape['id']) })
}

const cohortsReplaceStaticMembers = (): ToolBase<
    ReturnType<typeof CohortsReplaceStaticMembersSchema>,
    WithPostHogUrl<Schemas.Cohort>
> =>
    withUiApp('cohort', {
        name: 'cohorts-replace-static-members',
        schema: CohortsReplaceStaticMembersSchema(),
        handler: async (context: Context, params: z.infer<ReturnType<typeof CohortsReplaceStaticMembersSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.query !== undefined) {
                body['query'] = params.query
            }
            body['population_mode'] = 'replace'
            const result = await context.api.request<Schemas.Cohort>({
                method: 'PATCH',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/cohorts/${encodeURIComponent(String(params.id))}/`,
                body,
            })
            return await withPostHogUrl(context, result, `/cohorts/${result.id}`)
        },
    })

const CohortsRetrieveSchema = () => {
    const CohortsRetrieveParams = orvalSchemas.CohortsRetrieveParams()
    return CohortsRetrieveParams.omit({ project_id: true }).extend({
        id: z.preprocess(castStringToInt, CohortsRetrieveParams.shape['id']),
    })
}

const cohortsRetrieve = (): ToolBase<ReturnType<typeof CohortsRetrieveSchema>, WithPostHogUrl<Schemas.Cohort>> =>
    withUiApp('cohort', {
        name: 'cohorts-retrieve',
        schema: CohortsRetrieveSchema(),
        handler: async (context: Context, params: z.infer<ReturnType<typeof CohortsRetrieveSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const result = await context.api.request<Schemas.Cohort>({
                method: 'GET',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/cohorts/${encodeURIComponent(String(params.id))}/`,
            })
            const filtered = omitResponseFields(result, [
                'filters.properties.values.*.values.*.bytecode',
                'filters.properties.values.*.values.*.bytecode_error',
                'filters.properties.values.*.values.*.conditionHash',
                'filters.properties.values.*.bytecode',
                'filters.properties.values.*.bytecode_error',
                'filters.properties.values.*.conditionHash',
            ]) as typeof result
            return await withPostHogUrl(context, filtered, `/cohorts/${filtered.id}`)
        },
    })

const CohortsRmPersonFromStaticCohortPartialUpdateSchema = () => {
    const CohortsRemovePersonFromStaticCohortPartialUpdateBody =
        orvalSchemas.CohortsRemovePersonFromStaticCohortPartialUpdateBody()
    const CohortsRemovePersonFromStaticCohortPartialUpdateParams =
        orvalSchemas.CohortsRemovePersonFromStaticCohortPartialUpdateParams()
    return CohortsRemovePersonFromStaticCohortPartialUpdateParams.omit({ project_id: true }).extend(
        CohortsRemovePersonFromStaticCohortPartialUpdateBody.shape
    )
}

const cohortsRmPersonFromStaticCohortPartialUpdate = (): ToolBase<
    ReturnType<typeof CohortsRmPersonFromStaticCohortPartialUpdateSchema>,
    unknown
> => ({
    name: 'cohorts-rm-person-from-static-cohort-partial-update',
    schema: CohortsRmPersonFromStaticCohortPartialUpdateSchema(),
    handler: async (
        context: Context,
        params: z.infer<ReturnType<typeof CohortsRmPersonFromStaticCohortPartialUpdateSchema>>
    ) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.person_id !== undefined) {
            body['person_id'] = params.person_id
        }
        const result = await context.api.request<unknown>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/cohorts/${encodeURIComponent(String(params.id))}/remove_person_from_static_cohort/`,
            body,
        })
        return result
    },
})

const CohortsSetRealtimeSchema = () => {
    const CohortsRealtimeCreateBody = orvalSchemas.CohortsRealtimeCreateBody()
    const CohortsRealtimeCreateParams = orvalSchemas.CohortsRealtimeCreateParams()
    return CohortsRealtimeCreateParams.omit({ project_id: true })
        .extend(CohortsRealtimeCreateBody.shape)
        .extend({ id: z.preprocess(castStringToInt, CohortsRealtimeCreateParams.shape['id']) })
}

const cohortsSetRealtime = (): ToolBase<
    ReturnType<typeof CohortsSetRealtimeSchema>,
    WithPostHogUrl<Schemas.Cohort>
> => ({
    name: 'cohorts-set-realtime',
    schema: CohortsSetRealtimeSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof CohortsSetRealtimeSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.enabled !== undefined) {
            body['enabled'] = params.enabled
        }
        const result = await context.api.request<Schemas.Cohort>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/cohorts/${encodeURIComponent(String(params.id))}/realtime/`,
            body,
        })
        const filtered = omitResponseFields(result, [
            'filters.properties.values.*.values.*.bytecode',
            'filters.properties.values.*.values.*.bytecode_error',
            'filters.properties.values.*.values.*.conditionHash',
            'filters.properties.values.*.bytecode',
            'filters.properties.values.*.bytecode_error',
            'filters.properties.values.*.conditionHash',
        ]) as typeof result
        return await withPostHogUrl(context, filtered, `/cohorts/${filtered.id}`)
    },
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'cohorts-add-persons-to-static-cohort-partial-update': cohortsAddPersonsToStaticCohortPartialUpdate,
    'cohorts-create': cohortsCreate,
    'cohorts-list': cohortsList,
    'cohorts-partial-update': cohortsPartialUpdate,
    'cohorts-realtime-join-prepare': cohortsRealtimeJoinPrepare,
    'cohorts-realtime-join-execute': cohortsRealtimeJoinExecute,
    'cohorts-replace-static-members': cohortsReplaceStaticMembers,
    'cohorts-retrieve': cohortsRetrieve,
    'cohorts-rm-person-from-static-cohort-partial-update': cohortsRmPersonFromStaticCohortPartialUpdate,
    'cohorts-set-realtime': cohortsSetRealtime,
}
