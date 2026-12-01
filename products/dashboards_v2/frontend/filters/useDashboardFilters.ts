import type { FilterDefinition } from './filterDefinition'
import { type FiltersController, type TimeFilterOptions, useFiltersController } from './useFiltersController'

export type DashboardFiltersOptions = {
    /** The filter kinds viewers can add. Left out, the dashboard has no filters beyond the time range. */
    types?: FilterDefinition[]
    /** Offers a time range picker. Left out, the dashboard has no picker. */
    time?: TimeFilterOptions
}

const NO_TYPES: FilterDefinition[] = []

export function useDashboardFilters({ types, time }: DashboardFiltersOptions): FiltersController | undefined {
    const filters = useFiltersController(types ?? NO_TYPES, time)
    return types || time ? filters : undefined
}
