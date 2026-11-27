// AUTO-GENERATED from products/feature_flags/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/feature_flags/api'
import { withUiApp } from '@/resources/ui-apps'
import {
    FlagRulesV2UpdateInputSchema,
    UpdateFeatureFlagFiltersSchema,
    validateDistinctIdPersonIdExclusive,
} from '@/schema/tool-inputs'
import { castStringToInt, normalizeParamAliases } from '@/tools/cast-helpers'
import hooks_deleteFeatureFlag from '@/tools/featureFlags/conditionIdHooks'
import hooks_featureFlagGetDefinition from '@/tools/featureFlags/conditionIdHooks'
import hooks_featureFlagRollOutToEveryone from '@/tools/featureFlags/conditionIdHooks'
import hooks_featureFlagSetReleaseConditionRollout from '@/tools/featureFlags/conditionIdHooks'
import hooks_featureFlagsMyFlagsRetrieve from '@/tools/featureFlags/conditionIdHooks'
import hooks_createFeatureFlag from '@/tools/featureFlags/createFeatureFlagHooks'
import hooks_updateFeatureFlag from '@/tools/featureFlags/updateFeatureFlagHooks'
import { transformRequestBody, withToolHooks } from '@/tools/tool-hooks'
import { withPostHogUrl, pickResponseFields, type WithPostHogUrl } from '@/tools/tool-utils'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const CreateFeatureFlagSchema = () => {
    const FeatureFlagsCreateBody = orvalSchemas.FeatureFlagsCreateBody()
    return FeatureFlagsCreateBody.omit({ archived: true }).extend({
        filters: FeatureFlagsCreateBody.shape['filters'].describe(
            "Feature flag targeting configuration. If a save is refused because a cohort has an event-based condition, has realtime off or isn't ready, follow `cohorts-set-realtime`."
        ),
        is_remote_configuration: FeatureFlagsCreateBody.shape['is_remote_configuration'].describe(
            'Whether this flag delivers a payload instead of gating a feature (Remote Config mode). When true, set the delivered payload through the `filters` param under `filters.payloads.true` as a JSON-encoded string. There is no dedicated payload parameter.'
        ),
        ensure_experience_continuity: FeatureFlagsCreateBody.shape['ensure_experience_continuity'].describe(
            'Whether to persist the flag\'s value for a user across the anonymous-to-identified transition (the "persist across authentication steps" option in the UI). Keeps a user\'s evaluated value stable once they log in. Incompatible with `device_id` bucketing.'
        ),
        evaluation_runtime: FeatureFlagsCreateBody.shape['evaluation_runtime'].describe(
            'Where this flag is allowed to evaluate — `server` (server-side SDKs only), `client` (client-side SDKs only), or `all` (both). Defaults to `all`.'
        ),
        bucketing_identifier: FeatureFlagsCreateBody.shape['bucketing_identifier'].describe(
            'Identifier used to bucket users into rollout percentages and variants — `distinct_id` (user ID, the default) or `device_id`. Using `device_id` is incompatible with `ensure_experience_continuity=true`.'
        ),
    })
}

const createFeatureFlag = (): ToolBase<
    ReturnType<typeof CreateFeatureFlagSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'create-feature-flag',
    schema: CreateFeatureFlagSchema(),
    handler: withToolHooks(
        hooks_createFeatureFlag,
        async (context: Context, params: z.infer<ReturnType<typeof CreateFeatureFlagSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.key !== undefined) {
                body['key'] = params.key
            }
            if (params.name !== undefined) {
                body['name'] = params.name
            }
            if (params.filters !== undefined) {
                body['filters'] = params.filters
            }
            if (params.active !== undefined) {
                body['active'] = params.active
            }
            if (params.tags !== undefined) {
                body['tags'] = params.tags
            }
            if (params.evaluation_contexts !== undefined) {
                body['evaluation_contexts'] = params.evaluation_contexts
            }
            if (params.is_remote_configuration !== undefined) {
                body['is_remote_configuration'] = params.is_remote_configuration
            }
            if (params.ensure_experience_continuity !== undefined) {
                body['ensure_experience_continuity'] = params.ensure_experience_continuity
            }
            if (params.evaluation_runtime !== undefined) {
                body['evaluation_runtime'] = params.evaluation_runtime
            }
            if (params.bucketing_identifier !== undefined) {
                body['bucketing_identifier'] = params.bucketing_identifier
            }
            const result = await context.api.request<Schemas.FeatureFlag>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/`,
                body: await transformRequestBody(hooks_createFeatureFlag, context, params, body),
            })
            return await withPostHogUrl(context, result, `/feature-flags/${result.id}`)
        }
    ),
})

const DeleteFeatureFlagSchema = () => {
    const FeatureFlagsPartialUpdateBody = orvalSchemas.FeatureFlagsPartialUpdateBody()
    const FeatureFlagsPartialUpdateParams = orvalSchemas.FeatureFlagsPartialUpdateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsPartialUpdateParams.omit({ project_id: true })
            .extend(
                FeatureFlagsPartialUpdateBody.omit({
                    ask_rollback_reason: true,
                    rollback_reason: true,
                    rollback_reason_note: true,
                    key: true,
                    name: true,
                    filters: true,
                    active: true,
                    archived: true,
                    tags: true,
                    evaluation_contexts: true,
                    is_remote_configuration: true,
                    ensure_experience_continuity: true,
                    evaluation_runtime: true,
                    bucketing_identifier: true,
                    replicate_to: true,
                    replicated_parts: true,
                    take_over_existing_flags: true,
                    stop_replication: true,
                    condition_ids: true,
                }).shape
            )
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsPartialUpdateParams.shape['id']) })
    )
}

const deleteFeatureFlag = (): ToolBase<ReturnType<typeof DeleteFeatureFlagSchema>, Schemas.FeatureFlag> => ({
    name: 'delete-feature-flag',
    schema: DeleteFeatureFlagSchema(),
    handler: withToolHooks(
        hooks_deleteFeatureFlag,
        async (context: Context, params: z.infer<ReturnType<typeof DeleteFeatureFlagSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.version !== undefined) {
                body['version'] = params.version
            }
            body['deleted'] = true
            const result = await context.api.request<Schemas.FeatureFlag>({
                method: 'PATCH',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/`,
                body: await transformRequestBody(hooks_deleteFeatureFlag, context, params, body),
            })
            return result
        }
    ),
})

const FeatureFlagArchiveSchema = () => {
    const FeatureFlagsArchiveCreateParams = orvalSchemas.FeatureFlagsArchiveCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsArchiveCreateParams.omit({ project_id: true }).extend({
            id: z.preprocess(castStringToInt, FeatureFlagsArchiveCreateParams.shape['id']),
        })
    )
}

const featureFlagArchive = (): ToolBase<
    ReturnType<typeof FeatureFlagArchiveSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-archive',
    schema: FeatureFlagArchiveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagArchiveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.FeatureFlag>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/archive/`,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'key',
            'active',
            'archived',
            'status',
            'version',
        ]) as typeof result
        return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
    },
})

const FeatureFlagDeleteInProjectsSchema = () => {
    const OrgFeatureFlagsDeleteInProjectsBody = orvalSchemas.OrgFeatureFlagsDeleteInProjectsBody()
    return OrgFeatureFlagsDeleteInProjectsBody
}

const featureFlagDeleteInProjects = (): ToolBase<
    ReturnType<typeof FeatureFlagDeleteInProjectsSchema>,
    Schemas.DeleteFlagInProjectsResponse
> => ({
    name: 'feature-flag-delete-in-projects',
    schema: FeatureFlagDeleteInProjectsSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagDeleteInProjectsSchema>>) => {
        const orgId = await context.stateManager.getOrgID()
        const body: Record<string, unknown> = {}
        if (params.feature_flag_key !== undefined) {
            body['feature_flag_key'] = params.feature_flag_key
        }
        if (params.project_ids !== undefined) {
            body['project_ids'] = params.project_ids
        }
        const result = await context.api.request<Schemas.DeleteFlagInProjectsResponse>({
            method: 'POST',
            path: `/api/organizations/${encodeURIComponent(String(orgId))}/feature_flags/delete_in_projects/`,
            body,
        })
        return result
    },
})

const FeatureFlagDisableSchema = () => {
    const FeatureFlagsDisableCreateBody = orvalSchemas.FeatureFlagsDisableCreateBody()
    const FeatureFlagsDisableCreateParams = orvalSchemas.FeatureFlagsDisableCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsDisableCreateParams.omit({ project_id: true })
            .extend(FeatureFlagsDisableCreateBody.shape)
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsDisableCreateParams.shape['id']) })
    )
}

const featureFlagDisable = (): ToolBase<
    ReturnType<typeof FeatureFlagDisableSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-disable',
    schema: FeatureFlagDisableSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagDisableSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.version !== undefined) {
            body['version'] = params.version
        }
        const result = await context.api.request<Schemas.FeatureFlag>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/disable/`,
            body,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'key',
            'active',
            'archived',
            'status',
            'version',
        ]) as typeof result
        return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
    },
})

const FeatureFlagEnableSchema = () => {
    const FeatureFlagsEnableCreateBody = orvalSchemas.FeatureFlagsEnableCreateBody()
    const FeatureFlagsEnableCreateParams = orvalSchemas.FeatureFlagsEnableCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsEnableCreateParams.omit({ project_id: true })
            .extend(FeatureFlagsEnableCreateBody.shape)
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsEnableCreateParams.shape['id']) })
    )
}

const featureFlagEnable = (): ToolBase<
    ReturnType<typeof FeatureFlagEnableSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-enable',
    schema: FeatureFlagEnableSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagEnableSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.version !== undefined) {
            body['version'] = params.version
        }
        const result = await context.api.request<Schemas.FeatureFlag>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/enable/`,
            body,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'key',
            'active',
            'archived',
            'status',
            'version',
        ]) as typeof result
        return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
    },
})

const FeatureFlagGetAllSchema = () => {
    const FeatureFlagsListQueryParams = orvalSchemas.FeatureFlagsListQueryParams()
    return FeatureFlagsListQueryParams.extend({
        search: FeatureFlagsListQueryParams.shape['search'].describe(
            'Search by feature flag key or name (case-insensitive). Spaces, underscores, and hyphens count as the same separator. The words of the term must appear together and in order, so a shorter term matches more flags. Use this to find the flag ID for get/update/delete tools.'
        ),
        active: FeatureFlagsListQueryParams.shape['active'].describe(
            'Filter by flag state. `"true"` returns enabled flags, `"false"` returns disabled flags, and `"STALE"` returns enabled flags that PostHog classifies as stale.'
        ),
        limit: z.preprocess(castStringToInt, FeatureFlagsListQueryParams.shape['limit']).optional(),
        offset: z.preprocess(castStringToInt, FeatureFlagsListQueryParams.shape['offset']).optional(),
    })
}

const featureFlagGetAll = (): ToolBase<
    ReturnType<typeof FeatureFlagGetAllSchema>,
    WithPostHogUrl<Schemas.PaginatedFeatureFlagList>
> => ({
    name: 'feature-flag-get-all',
    schema: FeatureFlagGetAllSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagGetAllSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.PaginatedFeatureFlagList>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/`,
            query: {
                active: params.active,
                archived: params.archived,
                created_by_id: params.created_by_id,
                deleted: params.deleted,
                eligible_for_experiment: params.eligible_for_experiment,
                evaluation_runtime: params.evaluation_runtime,
                excluded_properties: params.excluded_properties,
                excluded_tags: params.excluded_tags,
                has_evaluation_contexts: params.has_evaluation_contexts,
                ids: params.ids,
                key: params.key,
                limit: params.limit,
                offset: params.offset,
                search: params.search,
                tags: params.tags,
                type: params.type,
            },
        })
        const filtered = {
            ...result,
            results: (result.results ?? []).map((item: any) =>
                pickResponseFields(item, [
                    'id',
                    'key',
                    'name',
                    'updated_at',
                    'status',
                    'tags',
                    'last_called_at',
                    'active',
                    'created_at',
                ])
            ),
        } as typeof result
        return await withPostHogUrl(
            context,
            {
                ...filtered,
                results: await Promise.all(
                    (filtered.results ?? []).map((item) => withPostHogUrl(context, item, `/feature-flags/${item.id}`))
                ),
            },
            '/feature-flags'
        )
    },
})

const FeatureFlagGetDefinitionSchema = () => {
    const FeatureFlagsRetrieveParams = orvalSchemas.FeatureFlagsRetrieveParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsRetrieveParams.omit({ project_id: true }).extend({
            id: z.preprocess(castStringToInt, FeatureFlagsRetrieveParams.shape['id']),
        })
    )
}

const featureFlagGetDefinition = (): ToolBase<
    ReturnType<typeof FeatureFlagGetDefinitionSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-get-definition',
    schema: FeatureFlagGetDefinitionSchema(),
    handler: withToolHooks(
        hooks_featureFlagGetDefinition,
        async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagGetDefinitionSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const result = await context.api.request<Schemas.FeatureFlag>({
                method: 'GET',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/`,
            })
            return await withPostHogUrl(context, result, `/feature-flags/${result.id}`)
        }
    ),
})

const FeatureFlagGetVersionSchema = () => {
    const FeatureFlagsVersionsRetrieveParams = orvalSchemas.FeatureFlagsVersionsRetrieveParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsVersionsRetrieveParams.omit({ project_id: true }).extend({
            id: z.preprocess(castStringToInt, FeatureFlagsVersionsRetrieveParams.shape['id']),
        })
    )
}

const featureFlagGetVersion = (): ToolBase<
    ReturnType<typeof FeatureFlagGetVersionSchema>,
    Schemas.FeatureFlagVersionResponse
> => ({
    name: 'feature-flag-get-version',
    schema: FeatureFlagGetVersionSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagGetVersionSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.FeatureFlagVersionResponse>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/versions/${encodeURIComponent(String(params.version_number))}/`,
        })
        return result
    },
})

const FeatureFlagReplicateAgainSchema = () => {
    const FeatureFlagsReplicateAgainCreateBody = orvalSchemas.FeatureFlagsReplicateAgainCreateBody()
    const FeatureFlagsReplicateAgainCreateParams = orvalSchemas.FeatureFlagsReplicateAgainCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsReplicateAgainCreateParams.omit({ project_id: true })
            .extend(FeatureFlagsReplicateAgainCreateBody.shape)
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsReplicateAgainCreateParams.shape['id']) })
    )
}

const featureFlagReplicateAgain = (): ToolBase<
    ReturnType<typeof FeatureFlagReplicateAgainSchema>,
    Schemas.FeatureFlagReplicationTarget[]
> => ({
    name: 'feature-flag-replicate-again',
    schema: FeatureFlagReplicateAgainSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagReplicateAgainSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.project_id !== undefined) {
            body['project_id'] = params.project_id
        }
        const result = await context.api.request<Schemas.FeatureFlagReplicationTarget[]>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/replicate_again/`,
            body,
        })
        return result
    },
})

const FeatureFlagReplicationLinksCreateSchema = () => {
    const FeatureFlagReplicationLinksCreateBody = orvalSchemas.FeatureFlagReplicationLinksCreateBody()
    return FeatureFlagReplicationLinksCreateBody
}

const featureFlagReplicationLinksCreate = (): ToolBase<
    ReturnType<typeof FeatureFlagReplicationLinksCreateSchema>,
    Schemas.FeatureFlagReplicationLink
> => ({
    name: 'feature-flag-replication-links-create',
    schema: FeatureFlagReplicationLinksCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagReplicationLinksCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.target_project_id !== undefined) {
            body['target_project_id'] = params.target_project_id
        }
        const result = await context.api.request<Schemas.FeatureFlagReplicationLink>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flag_replication_links/`,
            body,
        })
        return result
    },
})

const FeatureFlagReplicationLinksDeleteSchema = () => {
    const FeatureFlagReplicationLinksDestroyParams = orvalSchemas.FeatureFlagReplicationLinksDestroyParams()
    return FeatureFlagReplicationLinksDestroyParams.omit({ project_id: true })
}

const featureFlagReplicationLinksDelete = (): ToolBase<
    ReturnType<typeof FeatureFlagReplicationLinksDeleteSchema>,
    unknown
> => ({
    name: 'feature-flag-replication-links-delete',
    schema: FeatureFlagReplicationLinksDeleteSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagReplicationLinksDeleteSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<unknown>({
            method: 'DELETE',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flag_replication_links/${encodeURIComponent(String(params.id))}/`,
        })
        return result
    },
})

const FeatureFlagReplicationLinksListSchema = () => z.object({})

const featureFlagReplicationLinksList = (): ToolBase<
    ReturnType<typeof FeatureFlagReplicationLinksListSchema>,
    Schemas.FeatureFlagReplicationLink[]
> => ({
    name: 'feature-flag-replication-links-list',
    schema: FeatureFlagReplicationLinksListSchema(),
    handler: async (context: Context, _params: z.infer<ReturnType<typeof FeatureFlagReplicationLinksListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.FeatureFlagReplicationLink[]>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flag_replication_links/`,
        })
        return result
    },
})

const FeatureFlagReplicationPreviewSchema = () => {
    const FeatureFlagsReplicationPreviewRetrieveParams = orvalSchemas.FeatureFlagsReplicationPreviewRetrieveParams()
    const FeatureFlagsReplicationPreviewRetrieveQueryParams =
        orvalSchemas.FeatureFlagsReplicationPreviewRetrieveQueryParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsReplicationPreviewRetrieveParams.omit({ project_id: true })
            .extend(FeatureFlagsReplicationPreviewRetrieveQueryParams.shape)
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsReplicationPreviewRetrieveParams.shape['id']) })
    )
}

const featureFlagReplicationPreview = (): ToolBase<
    ReturnType<typeof FeatureFlagReplicationPreviewSchema>,
    Schemas.FeatureFlagReplicationPreview
> => ({
    name: 'feature-flag-replication-preview',
    schema: FeatureFlagReplicationPreviewSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagReplicationPreviewSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.FeatureFlagReplicationPreview>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/replication_preview/`,
            query: {
                project_id: params.project_id,
            },
        })
        return result
    },
})

const FeatureFlagRestoreSchema = () => {
    const FeatureFlagsPartialUpdateBody = orvalSchemas.FeatureFlagsPartialUpdateBody()
    const FeatureFlagsPartialUpdateParams = orvalSchemas.FeatureFlagsPartialUpdateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsPartialUpdateParams.omit({ project_id: true })
            .extend(
                FeatureFlagsPartialUpdateBody.omit({
                    ask_rollback_reason: true,
                    rollback_reason: true,
                    rollback_reason_note: true,
                    key: true,
                    name: true,
                    filters: true,
                    active: true,
                    archived: true,
                    tags: true,
                    evaluation_contexts: true,
                    is_remote_configuration: true,
                    ensure_experience_continuity: true,
                    evaluation_runtime: true,
                    bucketing_identifier: true,
                    version: true,
                    replicate_to: true,
                    replicated_parts: true,
                    take_over_existing_flags: true,
                    stop_replication: true,
                    condition_ids: true,
                }).shape
            )
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsPartialUpdateParams.shape['id']) })
    )
}

const featureFlagRestore = (): ToolBase<
    ReturnType<typeof FeatureFlagRestoreSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-restore',
    schema: FeatureFlagRestoreSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagRestoreSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        body['deleted'] = false
        const result = await context.api.request<Schemas.FeatureFlag>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/`,
            body,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'key',
            'active',
            'archived',
            'deleted',
            'status',
            'version',
        ]) as typeof result
        return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
    },
})

const FeatureFlagRestoreVersionSchema = () => {
    const FeatureFlagsVersionsRestoreCreateBody = orvalSchemas.FeatureFlagsVersionsRestoreCreateBody()
    const FeatureFlagsVersionsRestoreCreateParams = orvalSchemas.FeatureFlagsVersionsRestoreCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsVersionsRestoreCreateParams.omit({ project_id: true })
            .extend(FeatureFlagsVersionsRestoreCreateBody.shape)
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsVersionsRestoreCreateParams.shape['id']) })
    )
}

const featureFlagRestoreVersion = (): ToolBase<
    ReturnType<typeof FeatureFlagRestoreVersionSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-restore-version',
    schema: FeatureFlagRestoreVersionSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagRestoreVersionSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.ask_rollback_reason !== undefined) {
            body['ask_rollback_reason'] = params.ask_rollback_reason
        }
        if (params.rollback_reason !== undefined) {
            body['rollback_reason'] = params.rollback_reason
        }
        if (params.rollback_reason_note !== undefined) {
            body['rollback_reason_note'] = params.rollback_reason_note
        }
        if (params.version !== undefined) {
            body['version'] = params.version
        }
        const result = await context.api.request<Schemas.FeatureFlag>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/versions/${encodeURIComponent(String(params.version_number))}/restore/`,
            body,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'key',
            'name',
            'active',
            'archived',
            'filters',
            'version',
        ]) as typeof result
        return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
    },
})

const FeatureFlagRollOutToEveryoneSchema = () => {
    const FeatureFlagsRollOutToEveryoneCreateBody = orvalSchemas.FeatureFlagsRollOutToEveryoneCreateBody()
    const FeatureFlagsRollOutToEveryoneCreateParams = orvalSchemas.FeatureFlagsRollOutToEveryoneCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsRollOutToEveryoneCreateParams.omit({ project_id: true })
            .extend(FeatureFlagsRollOutToEveryoneCreateBody.shape)
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsRollOutToEveryoneCreateParams.shape['id']) })
    )
}

const featureFlagRollOutToEveryone = (): ToolBase<
    ReturnType<typeof FeatureFlagRollOutToEveryoneSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-roll-out-to-everyone',
    schema: FeatureFlagRollOutToEveryoneSchema(),
    handler: withToolHooks(
        hooks_featureFlagRollOutToEveryone,
        async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagRollOutToEveryoneSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.version !== undefined) {
                body['version'] = params.version
            }
            if (params.variant_key !== undefined) {
                body['variant_key'] = params.variant_key
            }
            const result = await context.api.request<Schemas.FeatureFlag>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/roll_out_to_everyone/`,
                body: await transformRequestBody(hooks_featureFlagRollOutToEveryone, context, params, body),
            })
            const filtered = pickResponseFields(result, [
                'id',
                'key',
                'active',
                'archived',
                'status',
                'version',
                'filters',
            ]) as typeof result
            return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
        }
    ),
})

const FeatureFlagRulesUpdateSchema = () => FlagRulesV2UpdateInputSchema

const featureFlagRulesUpdate = (): ToolBase<ReturnType<typeof FeatureFlagRulesUpdateSchema>, Schemas.FeatureFlag> => ({
    name: 'feature-flag-rules-update',
    schema: FeatureFlagRulesUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagRulesUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const parsedParams = FeatureFlagRulesUpdateSchema().parse(params)
        const { id, ...body } = parsedParams
        const result = await context.api.request<Schemas.FeatureFlag>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(id))}/`,
            body,
        })
        const filtered = pickResponseFields(result, ['id', 'key', 'active', 'version', 'filters']) as typeof result
        return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
    },
})

const FeatureFlagSetReleaseConditionRolloutSchema = () => {
    const FeatureFlagsSetReleaseConditionRolloutCreateBody =
        orvalSchemas.FeatureFlagsSetReleaseConditionRolloutCreateBody()
    const FeatureFlagsSetReleaseConditionRolloutCreateParams =
        orvalSchemas.FeatureFlagsSetReleaseConditionRolloutCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsSetReleaseConditionRolloutCreateParams.omit({ project_id: true })
            .extend(FeatureFlagsSetReleaseConditionRolloutCreateBody.shape)
            .extend({
                id: z.preprocess(castStringToInt, FeatureFlagsSetReleaseConditionRolloutCreateParams.shape['id']),
            })
    )
}

const featureFlagSetReleaseConditionRollout = (): ToolBase<
    ReturnType<typeof FeatureFlagSetReleaseConditionRolloutSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-set-release-condition-rollout',
    schema: FeatureFlagSetReleaseConditionRolloutSchema(),
    handler: withToolHooks(
        hooks_featureFlagSetReleaseConditionRollout,
        async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagSetReleaseConditionRolloutSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.condition_index !== undefined) {
                body['condition_index'] = params.condition_index
            }
            if (params.rollout_percentage !== undefined) {
                body['rollout_percentage'] = params.rollout_percentage
            }
            if (params.version !== undefined) {
                body['version'] = params.version
            }
            const result = await context.api.request<Schemas.FeatureFlag>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/set_release_condition_rollout/`,
                body: await transformRequestBody(hooks_featureFlagSetReleaseConditionRollout, context, params, body),
            })
            const filtered = pickResponseFields(result, [
                'id',
                'key',
                'active',
                'archived',
                'status',
                'version',
                'filters',
            ]) as typeof result
            return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
        }
    ),
})

const FeatureFlagSetReplicationSchema = () => {
    const FeatureFlagsPartialUpdateBody = orvalSchemas.FeatureFlagsPartialUpdateBody()
    const FeatureFlagsPartialUpdateParams = orvalSchemas.FeatureFlagsPartialUpdateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsPartialUpdateParams.omit({ project_id: true })
            .extend(
                FeatureFlagsPartialUpdateBody.omit({
                    ask_rollback_reason: true,
                    rollback_reason: true,
                    rollback_reason_note: true,
                    key: true,
                    name: true,
                    filters: true,
                    active: true,
                    archived: true,
                    tags: true,
                    evaluation_contexts: true,
                    is_remote_configuration: true,
                    ensure_experience_continuity: true,
                    evaluation_runtime: true,
                    bucketing_identifier: true,
                    version: true,
                    stop_replication: true,
                    condition_ids: true,
                }).shape
            )
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsPartialUpdateParams.shape['id']) })
    )
}

const featureFlagSetReplication = (): ToolBase<
    ReturnType<typeof FeatureFlagSetReplicationSchema>,
    Schemas.FeatureFlag
> => ({
    name: 'feature-flag-set-replication',
    schema: FeatureFlagSetReplicationSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagSetReplicationSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.replicate_to !== undefined) {
            body['replicate_to'] = params.replicate_to
        }
        if (params.replicated_parts !== undefined) {
            body['replicated_parts'] = params.replicated_parts
        }
        if (params.take_over_existing_flags !== undefined) {
            body['take_over_existing_flags'] = params.take_over_existing_flags
        }
        const result = await context.api.request<Schemas.FeatureFlag>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/`,
            body,
        })
        return result
    },
})

const FeatureFlagSyncReplicasSchema = () => {
    const FeatureFlagsSyncReplicasCreateParams = orvalSchemas.FeatureFlagsSyncReplicasCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsSyncReplicasCreateParams.omit({ project_id: true }).extend({
            id: z.preprocess(castStringToInt, FeatureFlagsSyncReplicasCreateParams.shape['id']),
        })
    )
}

const featureFlagSyncReplicas = (): ToolBase<
    ReturnType<typeof FeatureFlagSyncReplicasSchema>,
    Schemas.FeatureFlagReplicationTarget[]
> => ({
    name: 'feature-flag-sync-replicas',
    schema: FeatureFlagSyncReplicasSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagSyncReplicasSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.FeatureFlagReplicationTarget[]>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/sync_replicas/`,
        })
        return result
    },
})

const FeatureFlagUnarchiveSchema = () => {
    const FeatureFlagsUnarchiveCreateParams = orvalSchemas.FeatureFlagsUnarchiveCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsUnarchiveCreateParams.omit({ project_id: true }).extend({
            id: z.preprocess(castStringToInt, FeatureFlagsUnarchiveCreateParams.shape['id']),
        })
    )
}

const featureFlagUnarchive = (): ToolBase<
    ReturnType<typeof FeatureFlagUnarchiveSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'feature-flag-unarchive',
    schema: FeatureFlagUnarchiveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagUnarchiveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.FeatureFlag>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/unarchive/`,
        })
        const filtered = pickResponseFields(result, [
            'id',
            'key',
            'active',
            'archived',
            'status',
            'version',
        ]) as typeof result
        return await withPostHogUrl(context, filtered, `/feature-flags/${filtered.id}`)
    },
})

const FeatureFlagsActivityRetrieveSchema = () => {
    const FeatureFlagsActivityRetrieveParams = orvalSchemas.FeatureFlagsActivityRetrieveParams()
    const FeatureFlagsActivityRetrieveQueryParams = orvalSchemas.FeatureFlagsActivityRetrieveQueryParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsActivityRetrieveParams.omit({ project_id: true })
            .extend(FeatureFlagsActivityRetrieveQueryParams.shape)
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsActivityRetrieveParams.shape['id']) })
    )
}

const featureFlagsActivityRetrieve = (): ToolBase<
    ReturnType<typeof FeatureFlagsActivityRetrieveSchema>,
    Schemas.ActivityLogPaginatedResponse
> => ({
    name: 'feature-flags-activity-retrieve',
    schema: FeatureFlagsActivityRetrieveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsActivityRetrieveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.ActivityLogPaginatedResponse>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/activity/`,
            query: {
                limit: params.limit,
                page: params.page,
            },
        })
        return result
    },
})

const FeatureFlagsBulkDeleteCreateSchema = () => {
    const FeatureFlagsBulkDeleteCreateBody = orvalSchemas.FeatureFlagsBulkDeleteCreateBody()
    return FeatureFlagsBulkDeleteCreateBody
}

const featureFlagsBulkDeleteCreate = (): ToolBase<
    ReturnType<typeof FeatureFlagsBulkDeleteCreateSchema>,
    Schemas.BulkDeleteResponse
> => ({
    name: 'feature-flags-bulk-delete-create',
    schema: FeatureFlagsBulkDeleteCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsBulkDeleteCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.filters !== undefined) {
            body['filters'] = params.filters
        }
        if (params.ids !== undefined) {
            body['ids'] = params.ids
        }
        const result = await context.api.request<Schemas.BulkDeleteResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/bulk_delete/`,
            body,
        })
        return result
    },
})

const FeatureFlagsBulkKeysRetrieveSchema = () => {
    const FeatureFlagsBulkKeysRetrieveBody = orvalSchemas.FeatureFlagsBulkKeysRetrieveBody()
    return FeatureFlagsBulkKeysRetrieveBody
}

const featureFlagsBulkKeysRetrieve = (): ToolBase<
    ReturnType<typeof FeatureFlagsBulkKeysRetrieveSchema>,
    Schemas.BulkKeysResponse
> => ({
    name: 'feature-flags-bulk-keys-retrieve',
    schema: FeatureFlagsBulkKeysRetrieveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsBulkKeysRetrieveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.ids !== undefined) {
            body['ids'] = params.ids
        }
        const result = await context.api.request<Schemas.BulkKeysResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/bulk_keys/`,
            body,
        })
        return result
    },
})

const FeatureFlagsBulkUpdateTagsCreateSchema = () => {
    const FeatureFlagsBulkUpdateTagsCreateBody = orvalSchemas.FeatureFlagsBulkUpdateTagsCreateBody()
    return FeatureFlagsBulkUpdateTagsCreateBody
}

const featureFlagsBulkUpdateTagsCreate = (): ToolBase<
    ReturnType<typeof FeatureFlagsBulkUpdateTagsCreateSchema>,
    Schemas.BulkUpdateTagsResponse
> => ({
    name: 'feature-flags-bulk-update-tags-create',
    schema: FeatureFlagsBulkUpdateTagsCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsBulkUpdateTagsCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.ids !== undefined) {
            body['ids'] = params.ids
        }
        if (params.action !== undefined) {
            body['action'] = params.action
        }
        if (params.tags !== undefined) {
            body['tags'] = params.tags
        }
        const result = await context.api.request<Schemas.BulkUpdateTagsResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/bulk_update_tags/`,
            body,
        })
        return result
    },
})

const FeatureFlagsCopyDependenciesCheckSchema = () => {
    const FeatureFlagsCopyFlagsDependencyRequirementsCreateBody =
        orvalSchemas.FeatureFlagsCopyFlagsDependencyRequirementsCreateBody()
    return FeatureFlagsCopyFlagsDependencyRequirementsCreateBody
}

const featureFlagsCopyDependenciesCheck = (): ToolBase<
    ReturnType<typeof FeatureFlagsCopyDependenciesCheckSchema>,
    Schemas.CopyFlagsDependencyRequirementsResponse
> => ({
    name: 'feature-flags-copy-dependencies-check',
    schema: FeatureFlagsCopyDependenciesCheckSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsCopyDependenciesCheckSchema>>) => {
        const orgId = await context.stateManager.getOrgID()
        const body: Record<string, unknown> = {}
        if (params.feature_flag_key !== undefined) {
            body['feature_flag_key'] = params.feature_flag_key
        }
        if (params.from_project !== undefined) {
            body['from_project'] = params.from_project
        }
        if (params.target_project_ids !== undefined) {
            body['target_project_ids'] = params.target_project_ids
        }
        const result = await context.api.request<Schemas.CopyFlagsDependencyRequirementsResponse>({
            method: 'POST',
            path: `/api/organizations/${encodeURIComponent(String(orgId))}/feature_flags/copy_flags/dependency_requirements/`,
            body,
        })
        return result
    },
})

const FeatureFlagsCopyFlagsCreateSchema = () => {
    const FeatureFlagsCopyFlagsCreateBody = orvalSchemas.FeatureFlagsCopyFlagsCreateBody()
    return FeatureFlagsCopyFlagsCreateBody
}

const featureFlagsCopyFlagsCreate = (): ToolBase<
    ReturnType<typeof FeatureFlagsCopyFlagsCreateSchema>,
    Schemas.CopyFlagsResponse
> => ({
    name: 'feature-flags-copy-flags-create',
    schema: FeatureFlagsCopyFlagsCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsCopyFlagsCreateSchema>>) => {
        const orgId = await context.stateManager.getOrgID()
        const body: Record<string, unknown> = {}
        if (params.feature_flag_key !== undefined) {
            body['feature_flag_key'] = params.feature_flag_key
        }
        if (params.from_project !== undefined) {
            body['from_project'] = params.from_project
        }
        if (params.target_project_ids !== undefined) {
            body['target_project_ids'] = params.target_project_ids
        }
        if (params.copy_schedule !== undefined) {
            body['copy_schedule'] = params.copy_schedule
        }
        if (params.disable_copied_flag !== undefined) {
            body['disable_copied_flag'] = params.disable_copied_flag
        }
        if (params.copy_dependencies !== undefined) {
            body['copy_dependencies'] = params.copy_dependencies
        }
        if (params.stop_replication !== undefined) {
            body['stop_replication'] = params.stop_replication
        }
        const result = await context.api.request<Schemas.CopyFlagsResponse>({
            method: 'POST',
            path: `/api/organizations/${encodeURIComponent(String(orgId))}/feature_flags/copy_flags/`,
            body,
        })
        return result
    },
})

const FeatureFlagsDependentFlagsRetrieveSchema = () => {
    const FeatureFlagsDependentFlagsListParams = orvalSchemas.FeatureFlagsDependentFlagsListParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsDependentFlagsListParams.omit({ project_id: true }).extend({
            id: z.preprocess(castStringToInt, FeatureFlagsDependentFlagsListParams.shape['id']),
        })
    )
}

const featureFlagsDependentFlagsRetrieve = (): ToolBase<
    ReturnType<typeof FeatureFlagsDependentFlagsRetrieveSchema>,
    Schemas.DependentFlag[]
> => ({
    name: 'feature-flags-dependent-flags-retrieve',
    schema: FeatureFlagsDependentFlagsRetrieveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsDependentFlagsRetrieveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.DependentFlag[]>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/dependent_flags/`,
        })
        return result
    },
})

const FeatureFlagsEvaluationReasonsRetrieveSchema = () => {
    const FeatureFlagsEvaluationReasonsRetrieveQueryParams =
        orvalSchemas.FeatureFlagsEvaluationReasonsRetrieveQueryParams()
    return FeatureFlagsEvaluationReasonsRetrieveQueryParams
}

const featureFlagsEvaluationReasonsRetrieve = (): ToolBase<
    ReturnType<typeof FeatureFlagsEvaluationReasonsRetrieveSchema>,
    unknown
> => ({
    name: 'feature-flags-evaluation-reasons-retrieve',
    schema: FeatureFlagsEvaluationReasonsRetrieveSchema(),
    handler: async (
        context: Context,
        params: z.infer<ReturnType<typeof FeatureFlagsEvaluationReasonsRetrieveSchema>>
    ) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<unknown>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/evaluation_reasons/`,
            query: {
                distinct_id: params.distinct_id,
                flag_keys: params.flag_keys,
                groups: params.groups,
            },
        })
        return result
    },
})

const FeatureFlagsMyFlagsRetrieveSchema = () => {
    const FeatureFlagsMyFlagsRetrieveQueryParams = orvalSchemas.FeatureFlagsMyFlagsRetrieveQueryParams()
    return FeatureFlagsMyFlagsRetrieveQueryParams
}

const featureFlagsMyFlagsRetrieve = (): ToolBase<
    ReturnType<typeof FeatureFlagsMyFlagsRetrieveSchema>,
    WithPostHogUrl<Schemas.MyFlagsResponse[]>
> => ({
    name: 'feature-flags-my-flags-retrieve',
    schema: FeatureFlagsMyFlagsRetrieveSchema(),
    handler: withToolHooks(
        hooks_featureFlagsMyFlagsRetrieve,
        async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsMyFlagsRetrieveSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const result = await context.api.request<Schemas.MyFlagsResponse[]>({
                method: 'GET',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/my_flags/`,
                query: {
                    flag_keys: params.flag_keys,
                    groups: params.groups,
                },
            })
            return await withPostHogUrl(context, result, '/feature-flags')
        }
    ),
})

const FeatureFlagsStatusRetrieveSchema = () => {
    const FeatureFlagsStatusRetrieveParams = orvalSchemas.FeatureFlagsStatusRetrieveParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsStatusRetrieveParams.omit({ project_id: true }).extend({
            id: z.preprocess(castStringToInt, FeatureFlagsStatusRetrieveParams.shape['id']),
        })
    )
}

const featureFlagsStatusRetrieve = (): ToolBase<
    ReturnType<typeof FeatureFlagsStatusRetrieveSchema>,
    Schemas.FeatureFlagStatusResponse
> => ({
    name: 'feature-flags-status-retrieve',
    schema: FeatureFlagsStatusRetrieveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsStatusRetrieveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.FeatureFlagStatusResponse>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/status/`,
        })
        return result
    },
})

const FeatureFlagsTestEvaluationCreateSchema = () => {
    const FeatureFlagsTestEvaluationCreateBody = orvalSchemas.FeatureFlagsTestEvaluationCreateBody()
    const FeatureFlagsTestEvaluationCreateParams = orvalSchemas.FeatureFlagsTestEvaluationCreateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsTestEvaluationCreateParams.omit({ project_id: true })
            .extend(FeatureFlagsTestEvaluationCreateBody.shape)
            .extend({ id: z.preprocess(castStringToInt, FeatureFlagsTestEvaluationCreateParams.shape['id']) })
            .superRefine(validateDistinctIdPersonIdExclusive)
    )
}

const featureFlagsTestEvaluationCreate = (): ToolBase<
    ReturnType<typeof FeatureFlagsTestEvaluationCreateSchema>,
    Schemas.FeatureFlagTestEvaluationResponse
> =>
    withUiApp('feature-flag-testing', {
        name: 'feature-flags-test-evaluation-create',
        schema: FeatureFlagsTestEvaluationCreateSchema(),
        handler: async (
            context: Context,
            params: z.infer<ReturnType<typeof FeatureFlagsTestEvaluationCreateSchema>>
        ) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.distinct_id !== undefined) {
                body['distinct_id'] = params.distinct_id
            }
            if (params.person_id !== undefined) {
                body['person_id'] = params.person_id
            }
            if (params.timestamp !== undefined) {
                body['timestamp'] = params.timestamp
            }
            if (params.groups !== undefined) {
                body['groups'] = params.groups
            }
            const result = await context.api.request<Schemas.FeatureFlagTestEvaluationResponse>({
                method: 'POST',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/test_evaluation/`,
                body,
            })
            return result
        },
    })

const FeatureFlagsUserBlastRadiusCreateSchema = () => {
    const FeatureFlagsUserBlastRadiusCreateBody = orvalSchemas.FeatureFlagsUserBlastRadiusCreateBody()
    return FeatureFlagsUserBlastRadiusCreateBody
}

const featureFlagsUserBlastRadiusCreate = (): ToolBase<
    ReturnType<typeof FeatureFlagsUserBlastRadiusCreateSchema>,
    Schemas.UserBlastRadiusResponse
> => ({
    name: 'feature-flags-user-blast-radius-create',
    schema: FeatureFlagsUserBlastRadiusCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof FeatureFlagsUserBlastRadiusCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.condition !== undefined) {
            body['condition'] = params.condition
        }
        if (params.group_type_index !== undefined) {
            body['group_type_index'] = params.group_type_index
        }
        const result = await context.api.request<Schemas.UserBlastRadiusResponse>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/user_blast_radius/`,
            body,
        })
        return result
    },
})

const ScheduledChangesCreateSchema = () => {
    const ScheduledChangesCreateBody = orvalSchemas.ScheduledChangesCreateBody()
    return ScheduledChangesCreateBody
}

const scheduledChangesCreate = (): ToolBase<
    ReturnType<typeof ScheduledChangesCreateSchema>,
    Schemas.ScheduledChange
> => ({
    name: 'scheduled-changes-create',
    schema: ScheduledChangesCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ScheduledChangesCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.record_id !== undefined) {
            body['record_id'] = params.record_id
        }
        if (params.model_name !== undefined) {
            body['model_name'] = params.model_name
        }
        if (params.payload !== undefined) {
            body['payload'] = params.payload
        }
        if (params.scheduled_at !== undefined) {
            body['scheduled_at'] = params.scheduled_at
        }
        if (params.is_recurring !== undefined) {
            body['is_recurring'] = params.is_recurring
        }
        if (params.recurrence_interval !== undefined) {
            body['recurrence_interval'] = params.recurrence_interval
        }
        if (params.cron_expression !== undefined) {
            body['cron_expression'] = params.cron_expression
        }
        if (params.end_date !== undefined) {
            body['end_date'] = params.end_date
        }
        const result = await context.api.request<Schemas.ScheduledChange>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/scheduled_changes/`,
            body,
        })
        return result
    },
})

const ScheduledChangesDeleteSchema = () => {
    const ScheduledChangesDestroyParams = orvalSchemas.ScheduledChangesDestroyParams()
    return ScheduledChangesDestroyParams.omit({ project_id: true })
}

const scheduledChangesDelete = (): ToolBase<ReturnType<typeof ScheduledChangesDeleteSchema>, unknown> => ({
    name: 'scheduled-changes-delete',
    schema: ScheduledChangesDeleteSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ScheduledChangesDeleteSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<unknown>({
            method: 'DELETE',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/scheduled_changes/${encodeURIComponent(String(params.id))}/`,
        })
        return result
    },
})

const ScheduledChangesGetSchema = () => {
    const ScheduledChangesRetrieveParams = orvalSchemas.ScheduledChangesRetrieveParams()
    return ScheduledChangesRetrieveParams.omit({ project_id: true })
}

const scheduledChangesGet = (): ToolBase<ReturnType<typeof ScheduledChangesGetSchema>, Schemas.ScheduledChange> => ({
    name: 'scheduled-changes-get',
    schema: ScheduledChangesGetSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ScheduledChangesGetSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.ScheduledChange>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/scheduled_changes/${encodeURIComponent(String(params.id))}/`,
        })
        return result
    },
})

const ScheduledChangesListSchema = () => {
    const ScheduledChangesListQueryParams = orvalSchemas.ScheduledChangesListQueryParams()
    return ScheduledChangesListQueryParams.extend({
        model_name: ScheduledChangesListQueryParams.shape['model_name'].describe(
            'Filter by model type. Use "FeatureFlag" to see feature flag schedules.'
        ),
        record_id: ScheduledChangesListQueryParams.shape['record_id'].describe(
            'Filter by the ID of a specific feature flag.'
        ),
    })
}

const scheduledChangesList = (): ToolBase<
    ReturnType<typeof ScheduledChangesListSchema>,
    WithPostHogUrl<Schemas.PaginatedScheduledChangeList>
> => ({
    name: 'scheduled-changes-list',
    schema: ScheduledChangesListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ScheduledChangesListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.PaginatedScheduledChangeList>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/scheduled_changes/`,
            query: {
                limit: params.limit,
                model_name: params.model_name,
                offset: params.offset,
                record_id: params.record_id,
                record_ids: params.record_ids,
            },
        })
        return await withPostHogUrl(context, result, '/feature-flags')
    },
})

const ScheduledChangesUpdateSchema = () => {
    const ScheduledChangesPartialUpdateBody = orvalSchemas.ScheduledChangesPartialUpdateBody()
    const ScheduledChangesPartialUpdateParams = orvalSchemas.ScheduledChangesPartialUpdateParams()
    return ScheduledChangesPartialUpdateParams.omit({ project_id: true }).extend(
        ScheduledChangesPartialUpdateBody.shape
    )
}

const scheduledChangesUpdate = (): ToolBase<
    ReturnType<typeof ScheduledChangesUpdateSchema>,
    Schemas.ScheduledChange
> => ({
    name: 'scheduled-changes-update',
    schema: ScheduledChangesUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ScheduledChangesUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.record_id !== undefined) {
            body['record_id'] = params.record_id
        }
        if (params.model_name !== undefined) {
            body['model_name'] = params.model_name
        }
        if (params.payload !== undefined) {
            body['payload'] = params.payload
        }
        if (params.scheduled_at !== undefined) {
            body['scheduled_at'] = params.scheduled_at
        }
        if (params.is_recurring !== undefined) {
            body['is_recurring'] = params.is_recurring
        }
        if (params.recurrence_interval !== undefined) {
            body['recurrence_interval'] = params.recurrence_interval
        }
        if (params.cron_expression !== undefined) {
            body['cron_expression'] = params.cron_expression
        }
        if (params.end_date !== undefined) {
            body['end_date'] = params.end_date
        }
        const result = await context.api.request<Schemas.ScheduledChange>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/scheduled_changes/${encodeURIComponent(String(params.id))}/`,
            body,
        })
        return result
    },
})

const UpdateFeatureFlagSchema = () => {
    const FeatureFlagsPartialUpdateBody = orvalSchemas.FeatureFlagsPartialUpdateBody()
    const FeatureFlagsPartialUpdateParams = orvalSchemas.FeatureFlagsPartialUpdateParams()
    return z.preprocess(
        normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
        FeatureFlagsPartialUpdateParams.omit({ project_id: true })
            .extend(
                FeatureFlagsPartialUpdateBody.omit({
                    ask_rollback_reason: true,
                    rollback_reason: true,
                    rollback_reason_note: true,
                    replicate_to: true,
                    replicated_parts: true,
                    take_over_existing_flags: true,
                    condition_ids: true,
                }).shape
            )
            .extend({
                stop_replication: FeatureFlagsPartialUpdateBody.shape['stop_replication'].describe(
                    'Only for a flag that replicates from another project. An edit to its conditions, variants, payloads, name or key returns 409 and names the source. Tell the user that the edit stops the replication to this project, and send true only after they confirm.'
                ),
                id: z.preprocess(castStringToInt, FeatureFlagsPartialUpdateParams.shape['id']),
                filters: UpdateFeatureFlagFiltersSchema.optional(),
                is_remote_configuration: FeatureFlagsPartialUpdateBody.shape['is_remote_configuration'].describe(
                    'Whether this flag delivers a payload instead of gating a feature (Remote Config mode). When true, set the delivered payload through the `filters` param under `filters.payloads.true` as a JSON-encoded string. There is no dedicated payload parameter.'
                ),
                ensure_experience_continuity: FeatureFlagsPartialUpdateBody.shape[
                    'ensure_experience_continuity'
                ].describe(
                    'Whether to persist the flag\'s value for a user across the anonymous-to-identified transition (the "persist across authentication steps" option in the UI). Keeps a user\'s evaluated value stable once they log in. Incompatible with `device_id` bucketing.'
                ),
                evaluation_runtime: FeatureFlagsPartialUpdateBody.shape['evaluation_runtime'].describe(
                    'Where this flag is allowed to evaluate — `server` (server-side SDKs only), `client` (client-side SDKs only), or `all` (both). Defaults to `all`.'
                ),
                bucketing_identifier: FeatureFlagsPartialUpdateBody.shape['bucketing_identifier'].describe(
                    'Identifier used to bucket users into rollout percentages and variants — `distinct_id` (user ID, the default) or `device_id`. Using `device_id` is incompatible with `ensure_experience_continuity=true`.'
                ),
            })
    )
}

const updateFeatureFlag = (): ToolBase<
    ReturnType<typeof UpdateFeatureFlagSchema>,
    WithPostHogUrl<Schemas.FeatureFlag>
> => ({
    name: 'update-feature-flag',
    schema: UpdateFeatureFlagSchema(),
    handler: withToolHooks(
        hooks_updateFeatureFlag,
        async (context: Context, params: z.infer<ReturnType<typeof UpdateFeatureFlagSchema>>) => {
            const projectId = await context.stateManager.getProjectId()
            const body: Record<string, unknown> = {}
            if (params.key !== undefined) {
                body['key'] = params.key
            }
            if (params.name !== undefined) {
                body['name'] = params.name
            }
            if (params.filters !== undefined) {
                body['filters'] = params.filters
            }
            if (params.active !== undefined) {
                body['active'] = params.active
            }
            if (params.archived !== undefined) {
                body['archived'] = params.archived
            }
            if (params.tags !== undefined) {
                body['tags'] = params.tags
            }
            if (params.evaluation_contexts !== undefined) {
                body['evaluation_contexts'] = params.evaluation_contexts
            }
            if (params.is_remote_configuration !== undefined) {
                body['is_remote_configuration'] = params.is_remote_configuration
            }
            if (params.ensure_experience_continuity !== undefined) {
                body['ensure_experience_continuity'] = params.ensure_experience_continuity
            }
            if (params.evaluation_runtime !== undefined) {
                body['evaluation_runtime'] = params.evaluation_runtime
            }
            if (params.bucketing_identifier !== undefined) {
                body['bucketing_identifier'] = params.bucketing_identifier
            }
            if (params.version !== undefined) {
                body['version'] = params.version
            }
            if (params.stop_replication !== undefined) {
                body['stop_replication'] = params.stop_replication
            }
            const result = await context.api.request<Schemas.FeatureFlag>({
                method: 'PATCH',
                path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/${encodeURIComponent(String(params.id))}/`,
                body: await transformRequestBody(hooks_updateFeatureFlag, context, params, body),
            })
            return await withPostHogUrl(context, result, `/feature-flags/${result.id}`)
        }
    ),
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'create-feature-flag': createFeatureFlag,
    'delete-feature-flag': deleteFeatureFlag,
    'feature-flag-archive': featureFlagArchive,
    'feature-flag-delete-in-projects': featureFlagDeleteInProjects,
    'feature-flag-disable': featureFlagDisable,
    'feature-flag-enable': featureFlagEnable,
    'feature-flag-get-all': featureFlagGetAll,
    'feature-flag-get-definition': featureFlagGetDefinition,
    'feature-flag-get-version': featureFlagGetVersion,
    'feature-flag-replicate-again': featureFlagReplicateAgain,
    'feature-flag-replication-links-create': featureFlagReplicationLinksCreate,
    'feature-flag-replication-links-delete': featureFlagReplicationLinksDelete,
    'feature-flag-replication-links-list': featureFlagReplicationLinksList,
    'feature-flag-replication-preview': featureFlagReplicationPreview,
    'feature-flag-restore': featureFlagRestore,
    'feature-flag-restore-version': featureFlagRestoreVersion,
    'feature-flag-roll-out-to-everyone': featureFlagRollOutToEveryone,
    'feature-flag-rules-update': featureFlagRulesUpdate,
    'feature-flag-set-release-condition-rollout': featureFlagSetReleaseConditionRollout,
    'feature-flag-set-replication': featureFlagSetReplication,
    'feature-flag-sync-replicas': featureFlagSyncReplicas,
    'feature-flag-unarchive': featureFlagUnarchive,
    'feature-flags-activity-retrieve': featureFlagsActivityRetrieve,
    'feature-flags-bulk-delete-create': featureFlagsBulkDeleteCreate,
    'feature-flags-bulk-keys-retrieve': featureFlagsBulkKeysRetrieve,
    'feature-flags-bulk-update-tags-create': featureFlagsBulkUpdateTagsCreate,
    'feature-flags-copy-dependencies-check': featureFlagsCopyDependenciesCheck,
    'feature-flags-copy-flags-create': featureFlagsCopyFlagsCreate,
    'feature-flags-dependent-flags-retrieve': featureFlagsDependentFlagsRetrieve,
    'feature-flags-evaluation-reasons-retrieve': featureFlagsEvaluationReasonsRetrieve,
    'feature-flags-my-flags-retrieve': featureFlagsMyFlagsRetrieve,
    'feature-flags-status-retrieve': featureFlagsStatusRetrieve,
    'feature-flags-test-evaluation-create': featureFlagsTestEvaluationCreate,
    'feature-flags-user-blast-radius-create': featureFlagsUserBlastRadiusCreate,
    'scheduled-changes-create': scheduledChangesCreate,
    'scheduled-changes-delete': scheduledChangesDelete,
    'scheduled-changes-get': scheduledChangesGet,
    'scheduled-changes-list': scheduledChangesList,
    'scheduled-changes-update': scheduledChangesUpdate,
    'update-feature-flag': updateFeatureFlag,
}
