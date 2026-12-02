// AUTO-GENERATED from products/today/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/today/api'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const TodayPlacesListSchema = () => z.object({})

const todayPlacesList = (): ToolBase<ReturnType<typeof TodayPlacesListSchema>, Schemas.Places> => ({
    name: 'today-places-list',
    schema: TodayPlacesListSchema(),
    handler: async (context: Context, _params: z.infer<ReturnType<typeof TodayPlacesListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.Places>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/`,
        })
        return result
    },
})

const TodayPlacesCreateSchema = () => {
    const TodayPlacesCreateCreateBody = orvalSchemas.TodayPlacesCreateCreateBody()
    return TodayPlacesCreateCreateBody
}

const todayPlacesCreate = (): ToolBase<ReturnType<typeof TodayPlacesCreateSchema>, Schemas.Place> => ({
    name: 'today-places-create',
    schema: TodayPlacesCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TodayPlacesCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.name !== undefined) {
            body['name'] = params.name
        }
        if (params.icon !== undefined) {
            body['icon'] = params.icon
        }
        if (params.items !== undefined) {
            body['items'] = params.items
        }
        if (params.link !== undefined) {
            body['link'] = params.link
        }
        if (params.position !== undefined) {
            body['position'] = params.position
        }
        if (params.show_pinned !== undefined) {
            body['show_pinned'] = params.show_pinned
        }
        if (params.show_recents !== undefined) {
            body['show_recents'] = params.show_recents
        }
        if (params.all_products !== undefined) {
            body['all_products'] = params.all_products
        }
        const result = await context.api.request<Schemas.Place>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/create/`,
            body,
        })
        return result
    },
})

const TodayPlacesUpdateSchema = () => {
    const TodayPlacesPartialUpdateBody = orvalSchemas.TodayPlacesPartialUpdateBody()
    const TodayPlacesPartialUpdateParams = orvalSchemas.TodayPlacesPartialUpdateParams()
    return TodayPlacesPartialUpdateParams.omit({ project_id: true }).extend(TodayPlacesPartialUpdateBody.shape)
}

const todayPlacesUpdate = (): ToolBase<ReturnType<typeof TodayPlacesUpdateSchema>, Schemas.Place> => ({
    name: 'today-places-update',
    schema: TodayPlacesUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TodayPlacesUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.name !== undefined) {
            body['name'] = params.name
        }
        if (params.icon !== undefined) {
            body['icon'] = params.icon
        }
        if (params.show_pinned !== undefined) {
            body['show_pinned'] = params.show_pinned
        }
        if (params.show_recents !== undefined) {
            body['show_recents'] = params.show_recents
        }
        if (params.all_products !== undefined) {
            body['all_products'] = params.all_products
        }
        if (params.position !== undefined) {
            body['position'] = params.position
        }
        const result = await context.api.request<Schemas.Place>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/`,
            body,
        })
        return result
    },
})

const TodayPlacesDeleteSchema = () => {
    const TodayPlacesDestroyParams = orvalSchemas.TodayPlacesDestroyParams()
    return TodayPlacesDestroyParams.omit({ project_id: true })
}

const todayPlacesDelete = (): ToolBase<ReturnType<typeof TodayPlacesDeleteSchema>, Schemas.Place> => ({
    name: 'today-places-delete',
    schema: TodayPlacesDeleteSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TodayPlacesDeleteSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.Place>({
            method: 'DELETE',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/`,
        })
        return result
    },
})

const TodayPlacesItemsAddSchema = () => {
    const TodayPlacesItemsCreateBody = orvalSchemas.TodayPlacesItemsCreateBody()
    const TodayPlacesItemsCreateParams = orvalSchemas.TodayPlacesItemsCreateParams()
    return TodayPlacesItemsCreateParams.omit({ project_id: true }).extend(TodayPlacesItemsCreateBody.shape)
}

const todayPlacesItemsAdd = (): ToolBase<ReturnType<typeof TodayPlacesItemsAddSchema>, Schemas.Place> => ({
    name: 'today-places-items-add',
    schema: TodayPlacesItemsAddSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TodayPlacesItemsAddSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.items !== undefined) {
            body['items'] = params.items
        }
        if (params.position !== undefined) {
            body['position'] = params.position
        }
        const result = await context.api.request<Schemas.Place>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/items/`,
            body,
        })
        return result
    },
})

const TodayPlacesItemsUpdateSchema = () => {
    const TodayPlacesItemsPartialUpdateBody = orvalSchemas.TodayPlacesItemsPartialUpdateBody()
    const TodayPlacesItemsPartialUpdateParams = orvalSchemas.TodayPlacesItemsPartialUpdateParams()
    return TodayPlacesItemsPartialUpdateParams.omit({ project_id: true }).extend(
        TodayPlacesItemsPartialUpdateBody.shape
    )
}

const todayPlacesItemsUpdate = (): ToolBase<ReturnType<typeof TodayPlacesItemsUpdateSchema>, Schemas.Place> => ({
    name: 'today-places-items-update',
    schema: TodayPlacesItemsUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TodayPlacesItemsUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.label !== undefined) {
            body['label'] = params.label
        }
        if (params.icon !== undefined) {
            body['icon'] = params.icon
        }
        const result = await context.api.request<Schemas.Place>({
            method: 'PATCH',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/items/${encodeURIComponent(String(params.item_id))}/`,
            body,
        })
        return result
    },
})

const TodayPlacesItemsRemoveSchema = () => {
    const TodayPlacesItemsDestroyParams = orvalSchemas.TodayPlacesItemsDestroyParams()
    return TodayPlacesItemsDestroyParams.omit({ project_id: true })
}

const todayPlacesItemsRemove = (): ToolBase<ReturnType<typeof TodayPlacesItemsRemoveSchema>, Schemas.Place> => ({
    name: 'today-places-items-remove',
    schema: TodayPlacesItemsRemoveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TodayPlacesItemsRemoveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.Place>({
            method: 'DELETE',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/items/${encodeURIComponent(String(params.item_id))}/`,
        })
        return result
    },
})

const TodayPlacesItemsMoveSchema = () => {
    const TodayPlacesItemsMoveCreateBody = orvalSchemas.TodayPlacesItemsMoveCreateBody()
    const TodayPlacesItemsMoveCreateParams = orvalSchemas.TodayPlacesItemsMoveCreateParams()
    return TodayPlacesItemsMoveCreateParams.omit({ project_id: true }).extend(TodayPlacesItemsMoveCreateBody.shape)
}

const todayPlacesItemsMove = (): ToolBase<ReturnType<typeof TodayPlacesItemsMoveSchema>, Schemas.Place> => ({
    name: 'today-places-items-move',
    schema: TodayPlacesItemsMoveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TodayPlacesItemsMoveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.to_place_id !== undefined) {
            body['to_place_id'] = params.to_place_id
        }
        if (params.position !== undefined) {
            body['position'] = params.position
        }
        if (params.copy !== undefined) {
            body['copy'] = params.copy
        }
        const result = await context.api.request<Schemas.Place>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/items/${encodeURIComponent(String(params.item_id))}/move/`,
            body,
        })
        return result
    },
})

const TodayPlacesDisplayUpdateSchema = () => {
    const TodayPlacesDisplayUpdateBody = orvalSchemas.TodayPlacesDisplayUpdateBody()
    return TodayPlacesDisplayUpdateBody
}

const todayPlacesDisplayUpdate = (): ToolBase<ReturnType<typeof TodayPlacesDisplayUpdateSchema>, Schemas.Places> => ({
    name: 'today-places-display-update',
    schema: TodayPlacesDisplayUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof TodayPlacesDisplayUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.rail_display !== undefined) {
            body['rail_display'] = params.rail_display
        }
        const result = await context.api.request<Schemas.Places>({
            method: 'PUT',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/display/`,
            body,
        })
        return result
    },
})

const TodayPlacesResetSchema = () => z.object({})

const todayPlacesReset = (): ToolBase<ReturnType<typeof TodayPlacesResetSchema>, Schemas.Places> => ({
    name: 'today-places-reset',
    schema: TodayPlacesResetSchema(),
    handler: async (context: Context, _params: z.infer<ReturnType<typeof TodayPlacesResetSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.Places>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/reset/`,
        })
        return result
    },
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'today-places-list': todayPlacesList,
    'today-places-create': todayPlacesCreate,
    'today-places-update': todayPlacesUpdate,
    'today-places-delete': todayPlacesDelete,
    'today-places-items-add': todayPlacesItemsAdd,
    'today-places-items-update': todayPlacesItemsUpdate,
    'today-places-items-remove': todayPlacesItemsRemove,
    'today-places-items-move': todayPlacesItemsMove,
    'today-places-display-update': todayPlacesDisplayUpdate,
    'today-places-reset': todayPlacesReset,
}
