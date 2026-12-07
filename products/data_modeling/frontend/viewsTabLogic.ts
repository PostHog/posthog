import { MakeLogicType, actions, connect, kea, path, selectors } from 'kea'
import { loaders } from 'kea-loaders'

import api from 'lib/api'
import type { DataWarehouseSavedQuerySummary } from 'scenes/data-warehouse/saved_queries/dataWarehouseViewsLogic'
import { dataWarehouseViewsLogic } from 'scenes/data-warehouse/saved_queries/dataWarehouseViewsLogic'

import { DataWarehouseSavedQueryRunHistory } from '~/types'

export interface viewsTabLogicValues {
    dataWarehouseSavedQueries: DataWarehouseSavedQuerySummary[] // dataWarehouseViewsLogic
    enrichedViews: DataWarehouseSavedQuerySummary[]
    runHistoryMap: Record<string, DataWarehouseSavedQueryRunHistory[]>
    runHistoryMapLoading: boolean
}

export interface viewsTabLogicActions {
    loadRunHistory: (viewIds: string[]) => {
        viewIds: string[]
    }
    loadRunHistoryFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadRunHistorySuccess: (
        runHistoryMap: Record<string, DataWarehouseSavedQueryRunHistory[]>,
        payload?: {
            viewIds: string[]
        }
    ) => {
        runHistoryMap: Record<string, DataWarehouseSavedQueryRunHistory[]>
        payload?: {
            viewIds: string[]
        }
    }
}

export interface viewsTabLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        enrichedViews: (
            dataWarehouseSavedQueries: DataWarehouseSavedQuerySummary[],
            runHistoryMap: Record<string, DataWarehouseSavedQueryRunHistory[]>
        ) => DataWarehouseSavedQuerySummary[]
    }
}

export type viewsTabLogicType = MakeLogicType<
    viewsTabLogicValues,
    viewsTabLogicActions,
    Record<string, any>,
    viewsTabLogicMeta
>

export const viewsTabLogic = kea<viewsTabLogicType>([
    path(['scenes', 'data-warehouse', 'scene', 'viewsTabLogic']),
    connect(() => ({
        values: [dataWarehouseViewsLogic, ['dataWarehouseSavedQueries']],
    })),
    actions({
        loadRunHistory: (viewIds: string[]) => ({ viewIds }),
    }),
    loaders(({ values, cache }) => ({
        runHistoryMap: [
            {} as Record<string, DataWarehouseSavedQueryRunHistory[]>,
            {
                loadRunHistory: async ({ viewIds }) => {
                    const inFlight: Set<string> = (cache.runHistoryInFlight ??= new Set<string>())
                    const viewsToLoad = viewIds.filter((id) => !values.runHistoryMap[id] && !inFlight.has(id))
                    if (viewsToLoad.length === 0) {
                        return values.runHistoryMap
                    }
                    viewsToLoad.forEach((id) => inFlight.add(id))

                    const results = await Promise.all(
                        viewsToLoad.map(async (viewId) => {
                            try {
                                const data = await api.dataWarehouseSavedQueries.runHistory(viewId)
                                return { viewId, data: data.run_history }
                            } catch (error) {
                                console.error(`Failed to load run history for view ${viewId}:`, error)
                                return { viewId, data: [] }
                            }
                        })
                    )
                    viewsToLoad.forEach((id) => inFlight.delete(id))

                    const newMap = { ...values.runHistoryMap }
                    results.forEach(({ viewId, data }) => {
                        newMap[viewId] = data
                    })
                    return newMap
                },
            },
        ],
    })),
    selectors({
        enrichedViews: [
            (s) => [s.dataWarehouseSavedQueries, s.runHistoryMap],
            (
                queries: DataWarehouseSavedQuerySummary[],
                runHistoryMap: Record<string, DataWarehouseSavedQueryRunHistory[]>
            ): DataWarehouseSavedQuerySummary[] =>
                queries.map((query) => ({
                    ...query,
                    run_history: query.is_materialized ? runHistoryMap[query.id] : undefined,
                })),
        ],
    }),
])
