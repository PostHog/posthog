// AUTO-GENERATED from products/today/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/today/api'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const PlacesCreateSchema = () => {
    const TodayPlacesCreateCreateBody = orvalSchemas.TodayPlacesCreateCreateBody()
    return TodayPlacesCreateCreateBody
}

const placesCreate = (): ToolBase<ReturnType<typeof PlacesCreateSchema>, Schemas.Place> => ({
    name: 'places-create',
    schema: PlacesCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesCreateSchema>>) => {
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

const PlacesDeleteSchema = () => {
    const TodayPlacesDestroyParams = orvalSchemas.TodayPlacesDestroyParams()
    return TodayPlacesDestroyParams.omit({ project_id: true })
}

const placesDelete = (): ToolBase<ReturnType<typeof PlacesDeleteSchema>, Schemas.Place> => ({
    name: 'places-delete',
    schema: PlacesDeleteSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesDeleteSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.Place>({
            method: 'DELETE',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/`,
        })
        return result
    },
})

const PlacesDisplayUpdateSchema = () => {
    const TodayPlacesDisplayUpdateBody = orvalSchemas.TodayPlacesDisplayUpdateBody()
    return TodayPlacesDisplayUpdateBody
}

const placesDisplayUpdate = (): ToolBase<ReturnType<typeof PlacesDisplayUpdateSchema>, Schemas.Places> => ({
    name: 'places-display-update',
    schema: PlacesDisplayUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesDisplayUpdateSchema>>) => {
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

const PlacesIconUpdateSchema = () => {
    const TodayPlacesIconUpdateBody = orvalSchemas.TodayPlacesIconUpdateBody()
    const TodayPlacesIconUpdateParams = orvalSchemas.TodayPlacesIconUpdateParams()
    return TodayPlacesIconUpdateParams.omit({ project_id: true }).extend(TodayPlacesIconUpdateBody.shape)
}

const placesIconUpdate = (): ToolBase<ReturnType<typeof PlacesIconUpdateSchema>, Schemas.Place> => ({
    name: 'places-icon-update',
    schema: PlacesIconUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesIconUpdateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.item_id !== undefined) {
            body['item_id'] = params.item_id
        }
        if (params.icon !== undefined) {
            body['icon'] = params.icon
        }
        const result = await context.api.request<Schemas.Place>({
            method: 'PUT',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/icon/`,
            body,
        })
        return result
    },
})

const PlacesIconsListSchema = () => z.object({})

const placesIconsList = (): ToolBase<ReturnType<typeof PlacesIconsListSchema>, Schemas.PlaceIcons> => ({
    name: 'places-icons-list',
    schema: PlacesIconsListSchema(),
    handler: async (context: Context, _params: z.infer<ReturnType<typeof PlacesIconsListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.PlaceIcons>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/icons/`,
        })
        return result
    },
})

const PlacesItemsAddSchema = () => {
    const TodayPlacesItemsCreateBody = orvalSchemas.TodayPlacesItemsCreateBody()
    const TodayPlacesItemsCreateParams = orvalSchemas.TodayPlacesItemsCreateParams()
    return TodayPlacesItemsCreateParams.omit({ project_id: true }).extend(TodayPlacesItemsCreateBody.shape)
}

const placesItemsAdd = (): ToolBase<ReturnType<typeof PlacesItemsAddSchema>, Schemas.Place> => ({
    name: 'places-items-add',
    schema: PlacesItemsAddSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesItemsAddSchema>>) => {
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

const PlacesItemsMoveSchema = () => {
    const TodayPlacesItemsMoveCreateBody = orvalSchemas.TodayPlacesItemsMoveCreateBody()
    const TodayPlacesItemsMoveCreateParams = orvalSchemas.TodayPlacesItemsMoveCreateParams()
    return TodayPlacesItemsMoveCreateParams.omit({ project_id: true }).extend(TodayPlacesItemsMoveCreateBody.shape)
}

const placesItemsMove = (): ToolBase<ReturnType<typeof PlacesItemsMoveSchema>, Schemas.Place> => ({
    name: 'places-items-move',
    schema: PlacesItemsMoveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesItemsMoveSchema>>) => {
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

const PlacesItemsRemoveSchema = () => {
    const TodayPlacesItemsDestroyParams = orvalSchemas.TodayPlacesItemsDestroyParams()
    return TodayPlacesItemsDestroyParams.omit({ project_id: true })
}

const placesItemsRemove = (): ToolBase<ReturnType<typeof PlacesItemsRemoveSchema>, Schemas.Place> => ({
    name: 'places-items-remove',
    schema: PlacesItemsRemoveSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesItemsRemoveSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.Place>({
            method: 'DELETE',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/${encodeURIComponent(String(params.place_id))}/items/${encodeURIComponent(String(params.item_id))}/`,
        })
        return result
    },
})

const PlacesItemsUpdateSchema = () => {
    const TodayPlacesItemsPartialUpdateBody = orvalSchemas.TodayPlacesItemsPartialUpdateBody()
    const TodayPlacesItemsPartialUpdateParams = orvalSchemas.TodayPlacesItemsPartialUpdateParams()
    return TodayPlacesItemsPartialUpdateParams.omit({ project_id: true }).extend(
        TodayPlacesItemsPartialUpdateBody.shape
    )
}

const placesItemsUpdate = (): ToolBase<ReturnType<typeof PlacesItemsUpdateSchema>, Schemas.Place> => ({
    name: 'places-items-update',
    schema: PlacesItemsUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesItemsUpdateSchema>>) => {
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

const PlacesListSchema = () => z.object({})

const placesList = (): ToolBase<ReturnType<typeof PlacesListSchema>, Schemas.Places> => ({
    name: 'places-list',
    schema: PlacesListSchema(),
    handler: async (context: Context, _params: z.infer<ReturnType<typeof PlacesListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.Places>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/`,
        })
        return result
    },
})

const PlacesResetSchema = () => z.object({})

const placesReset = (): ToolBase<ReturnType<typeof PlacesResetSchema>, Schemas.Places> => ({
    name: 'places-reset',
    schema: PlacesResetSchema(),
    handler: async (context: Context, _params: z.infer<ReturnType<typeof PlacesResetSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.Places>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/today/places/reset/`,
        })
        return result
    },
})

const PlacesUpdateSchema = () => {
    const TodayPlacesPartialUpdateBody = orvalSchemas.TodayPlacesPartialUpdateBody()
    const TodayPlacesPartialUpdateParams = orvalSchemas.TodayPlacesPartialUpdateParams()
    return TodayPlacesPartialUpdateParams.omit({ project_id: true }).extend(TodayPlacesPartialUpdateBody.shape)
}

const placesUpdate = (): ToolBase<ReturnType<typeof PlacesUpdateSchema>, Schemas.Place> => ({
    name: 'places-update',
    schema: PlacesUpdateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof PlacesUpdateSchema>>) => {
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

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'places-create': placesCreate,
    'places-delete': placesDelete,
    'places-display-update': placesDisplayUpdate,
    'places-icon-update': placesIconUpdate,
    'places-icons-list': placesIconsList,
    'places-items-add': placesItemsAdd,
    'places-items-move': placesItemsMove,
    'places-items-remove': placesItemsRemove,
    'places-items-update': placesItemsUpdate,
    'places-list': placesList,
    'places-reset': placesReset,
    'places-update': placesUpdate,
}
