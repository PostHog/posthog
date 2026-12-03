// AUTO-GENERATED from products/context_layer/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/context_layer/api'
import { WikiPageReadLimitSchema } from '@/schema/tool-inputs'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const ContextWikiChannelResolveSchema = () => {
    const ContextLayerAgentChannelPagesRetrieveParams = orvalSchemas.ContextLayerAgentChannelPagesRetrieveParams()
    return ContextLayerAgentChannelPagesRetrieveParams.omit({ project_id: true })
}

const contextWikiChannelResolve = (): ToolBase<
    ReturnType<typeof ContextWikiChannelResolveSchema>,
    Schemas.ChannelWikiPage
> => ({
    name: 'context-wiki-channel-resolve',
    schema: ContextWikiChannelResolveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ContextWikiChannelResolveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.ChannelWikiPage>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/channel-pages/${encodeURIComponent(String(params.channel_id))}/`,
        })
        return result
    },
})

const ContextWikiPageRetrieveSchema = () => {
    const ContextLayerAgentPagesRetrieveQueryParams = orvalSchemas.ContextLayerAgentPagesRetrieveQueryParams()
    return ContextLayerAgentPagesRetrieveQueryParams.extend({ limit: WikiPageReadLimitSchema })
}

const contextWikiPageRetrieve = (): ToolBase<ReturnType<typeof ContextWikiPageRetrieveSchema>, Schemas.WikiPage> => ({
    name: 'context-wiki-page-retrieve',
    schema: ContextWikiPageRetrieveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ContextWikiPageRetrieveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.WikiPage>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/pages/`,
            query: {
                head_sha: params.head_sha,
                limit: params.limit,
                offset: params.offset,
                path: params.path,
            },
        })
        return result
    },
})

const ContextWikiPageUpdateSchema = () => {
    const ContextLayerAgentPagesUpdateBody = orvalSchemas.ContextLayerAgentPagesUpdateBody()
    return ContextLayerAgentPagesUpdateBody
}

const contextWikiPageUpdate = (): ToolBase<
    ReturnType<typeof ContextWikiPageUpdateSchema>,
    Schemas.ContextLayerStatus
> => ({
    name: 'context-wiki-page-update',
    schema: ContextWikiPageUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof ContextWikiPageUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.path !== undefined) {
            body['path'] = params.path
        }
        if (params.content !== undefined) {
            body['content'] = params.content
        }
        if (params.base_head !== undefined) {
            body['base_head'] = params.base_head
        }
        const result = await context.api.request<Schemas.ContextLayerStatus>({
            method: 'PUT',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/pages/`,
            body,
        })
        return result
    },
})

const TaskContextWikiChannelResolveSchema = () => {
    const ContextLayerAgentChannelPagesRetrieveParams = orvalSchemas.ContextLayerAgentChannelPagesRetrieveParams()
    return ContextLayerAgentChannelPagesRetrieveParams.omit({ project_id: true })
}

const taskContextWikiChannelResolve = (): ToolBase<
    ReturnType<typeof TaskContextWikiChannelResolveSchema>,
    Schemas.ChannelWikiPage
> => ({
    name: 'task-context-wiki-channel-resolve',
    schema: TaskContextWikiChannelResolveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiChannelResolveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.ChannelWikiPage>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/channel-pages/${encodeURIComponent(String(params.channel_id))}/`,
        })
        return result
    },
})

const TaskContextWikiPageProposeSchema = () => {
    const ContextLayerAgentProposalsCreateBody = orvalSchemas.ContextLayerAgentProposalsCreateBody()
    return ContextLayerAgentProposalsCreateBody
}

const taskContextWikiPagePropose = (): ToolBase<
    ReturnType<typeof TaskContextWikiPageProposeSchema>,
    Schemas.WikiPageProposal
> => ({
    name: 'task-context-wiki-page-propose',
    schema: TaskContextWikiPageProposeSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiPageProposeSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.path !== undefined) {
            body['path'] = params.path
        }
        if (params.content !== undefined) {
            body['content'] = params.content
        }
        if (params.base_head !== undefined) {
            body['base_head'] = params.base_head
        }
        const result = await context.api.request<Schemas.WikiPageProposal>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/proposals/`,
            body,
        })
        return result
    },
})

const TaskContextWikiPageRetrieveSchema = () => {
    const ContextLayerAgentPagesRetrieveQueryParams = orvalSchemas.ContextLayerAgentPagesRetrieveQueryParams()
    return ContextLayerAgentPagesRetrieveQueryParams.extend({ limit: WikiPageReadLimitSchema })
}

const taskContextWikiPageRetrieve = (): ToolBase<
    ReturnType<typeof TaskContextWikiPageRetrieveSchema>,
    Schemas.WikiPage
> => ({
    name: 'task-context-wiki-page-retrieve',
    schema: TaskContextWikiPageRetrieveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiPageRetrieveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.WikiPage>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/pages/`,
            query: {
                head_sha: params.head_sha,
                limit: params.limit,
                offset: params.offset,
                path: params.path,
            },
        })
        return result
    },
})

const TaskContextWikiPageUpdateSchema = () => {
    const ContextLayerAgentPagesUpdateBody = orvalSchemas.ContextLayerAgentPagesUpdateBody()
    return ContextLayerAgentPagesUpdateBody
}

const taskContextWikiPageUpdate = (): ToolBase<
    ReturnType<typeof TaskContextWikiPageUpdateSchema>,
    Schemas.ContextLayerStatus
> => ({
    name: 'task-context-wiki-page-update',
    schema: TaskContextWikiPageUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiPageUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.path !== undefined) {
            body['path'] = params.path
        }
        if (params.content !== undefined) {
            body['content'] = params.content
        }
        if (params.base_head !== undefined) {
            body['base_head'] = params.base_head
        }
        const result = await context.api.request<Schemas.ContextLayerStatus>({
            method: 'PUT',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/pages/`,
            body,
        })
        return result
    },
})

const TaskContextWikiDreamPagesListSchema = () => {
    const ContextLayerAgentDreamTreeRetrieveQueryParams = orvalSchemas.ContextLayerAgentDreamTreeRetrieveQueryParams()
    return ContextLayerAgentDreamTreeRetrieveQueryParams
}

const taskContextWikiDreamPagesList = (): ToolBase<
    ReturnType<typeof TaskContextWikiDreamPagesListSchema>,
    Schemas.WikiTree
> => ({
    name: 'task-context-wiki-dream-pages-list',
    schema: TaskContextWikiDreamPagesListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiDreamPagesListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.WikiTree>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/dream/tree/`,
            query: {
                search: params.search,
            },
        })
        return result
    },
})

const TaskContextWikiDreamPageRetrieveSchema = () => {
    const ContextLayerAgentDreamPagesRetrieveQueryParams = orvalSchemas.ContextLayerAgentDreamPagesRetrieveQueryParams()
    return ContextLayerAgentDreamPagesRetrieveQueryParams.extend({ limit: WikiPageReadLimitSchema })
}

const taskContextWikiDreamPageRetrieve = (): ToolBase<
    ReturnType<typeof TaskContextWikiDreamPageRetrieveSchema>,
    Schemas.WikiPage
> => ({
    name: 'task-context-wiki-dream-page-retrieve',
    schema: TaskContextWikiDreamPageRetrieveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiDreamPageRetrieveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.WikiPage>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/dream/pages/`,
            query: {
                head_sha: params.head_sha,
                limit: params.limit,
                offset: params.offset,
                path: params.path,
            },
        })
        return result
    },
})

const TaskContextWikiDreamPageUpdateSchema = () => {
    const ContextLayerAgentDreamPagesUpdateBody = orvalSchemas.ContextLayerAgentDreamPagesUpdateBody()
    return ContextLayerAgentDreamPagesUpdateBody
}

const taskContextWikiDreamPageUpdate = (): ToolBase<
    ReturnType<typeof TaskContextWikiDreamPageUpdateSchema>,
    unknown
> => ({
    name: 'task-context-wiki-dream-page-update',
    schema: TaskContextWikiDreamPageUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiDreamPageUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.path !== undefined) {
            body['path'] = params.path
        }
        if (params.content !== undefined) {
            body['content'] = params.content
        }
        if (params.base_head !== undefined) {
            body['base_head'] = params.base_head
        }
        const result = await context.api.request<unknown>({
            method: 'PUT',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/dream/pages/`,
            body,
        })
        return result
    },
})

const TaskContextWikiDreamPageDeleteSchema = () => {
    const ContextLayerAgentDreamDeletionsCreateBody = orvalSchemas.ContextLayerAgentDreamDeletionsCreateBody()
    return ContextLayerAgentDreamDeletionsCreateBody
}

const taskContextWikiDreamPageDelete = (): ToolBase<
    ReturnType<typeof TaskContextWikiDreamPageDeleteSchema>,
    unknown
> => ({
    name: 'task-context-wiki-dream-page-delete',
    schema: TaskContextWikiDreamPageDeleteSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiDreamPageDeleteSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.path !== undefined) {
            body['path'] = params.path
        }
        if (params.base_head !== undefined) {
            body['base_head'] = params.base_head
        }
        const result = await context.api.request<unknown>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/dream/deletions/`,
            body,
        })
        return result
    },
})

const TaskContextWikiDreamCheckSchema = () => z.object({})

const taskContextWikiDreamCheck = (): ToolBase<
    ReturnType<typeof TaskContextWikiDreamCheckSchema>,
    Schemas.WikiHealthReport
> => ({
    name: 'task-context-wiki-dream-check',
    schema: TaskContextWikiDreamCheckSchema(),
    handler: async (context: Context, _params: z.infer<ReturnType<typeof TaskContextWikiDreamCheckSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.WikiHealthReport>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/dream/report/`,
        })
        return result
    },
})

const TaskContextWikiDreamPublishSchema = () => {
    const ContextLayerAgentDreamPublishCreateBody = orvalSchemas.ContextLayerAgentDreamPublishCreateBody()
    return ContextLayerAgentDreamPublishCreateBody
}

const taskContextWikiDreamPublish = (): ToolBase<
    ReturnType<typeof TaskContextWikiDreamPublishSchema>,
    Schemas.ContextLayerStatus
> => ({
    name: 'task-context-wiki-dream-publish',
    schema: TaskContextWikiDreamPublishSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TaskContextWikiDreamPublishSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.summary !== undefined) {
            body['summary'] = params.summary
        }
        const result = await context.api.request<Schemas.ContextLayerStatus>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/context_layer/agent/dream/publish/`,
            body,
        })
        return result
    },
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'context-wiki-channel-resolve': contextWikiChannelResolve,
    'context-wiki-page-retrieve': contextWikiPageRetrieve,
    'context-wiki-page-update': contextWikiPageUpdate,
    'task-context-wiki-channel-resolve': taskContextWikiChannelResolve,
    'task-context-wiki-page-propose': taskContextWikiPagePropose,
    'task-context-wiki-page-retrieve': taskContextWikiPageRetrieve,
    'task-context-wiki-page-update': taskContextWikiPageUpdate,
    'task-context-wiki-dream-pages-list': taskContextWikiDreamPagesList,
    'task-context-wiki-dream-page-retrieve': taskContextWikiDreamPageRetrieve,
    'task-context-wiki-dream-page-update': taskContextWikiDreamPageUpdate,
    'task-context-wiki-dream-page-delete': taskContextWikiDreamPageDelete,
    'task-context-wiki-dream-check': taskContextWikiDreamCheck,
    'task-context-wiki-dream-publish': taskContextWikiDreamPublish,
}
