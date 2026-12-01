import { createContext, useContext } from 'react'

import type { SavedFilter } from '../dashboard/document/dashboardTypes'
import { type FilterSpec, findFilterType } from './filterSpec'
import { type TimeRange, timeRangeSchema } from './time/timeRangeSchema'
import type { FiltersController } from './useFiltersController'

/**
 * The time range is a filter value like any other, so it shares the values, the URL and `onValueChange`. Its value key
 * starts with `$` so it never meets a saved filter's id; `TIME_FILTER_TYPE` is its name among filter types, such as in
 * a chart's `ignoredFilterTypes`, where it keeps the chart on its own saved range.
 */
export const TIME_FILTER_ID = '$time'
export const TIME_FILTER_TYPE = 'time'

/** The viewer's picked time range. A value that is not a range, such as one from an edited URL, counts as none. */
export function pickedTime(values: Record<string, unknown>): TimeRange | undefined {
    const parsed = timeRangeSchema.safeParse(filterValue(values, TIME_FILTER_ID))
    return parsed.success ? parsed.data : undefined
}

export function setTime(onValueChange: FiltersController['onValueChange'], time: TimeRange | undefined): void {
    onValueChange(TIME_FILTER_ID, time)
}

export type AppliedFilter<Config = unknown, Value = unknown> = {
    id: string
    type: string
    config: Config
    value: Value
}

export type ActiveFilters = {
    /** Overrides each panel's own time range. Left out, every panel keeps its own. */
    time?: TimeRange
    filters: AppliedFilter[]
}

/**
 * The time range and filters that apply to the panels inside it. `DashboardView` provides the dashboard's, and a host
 * that renders a panel on its own can provide its own, so panels never read the dashboard to get them.
 */
export const FiltersContext = createContext<ActiveFilters>({ filters: [] })

/**
 * The host's filter controls, time range included, so a panel can change them as well as read them. Left out when the
 * dashboard has none. Only panels that change filters read this, because it changes with every picked value.
 */
export const FilterControlsContext = createContext<FilterControls>({})

export type FilterControls = {
    filters?: FiltersController
    /** The filters the dashboard has, so a panel can set the value of one it didn't render, such as from a chart click. */
    saved?: SavedFilter[]
}

/** A filter's value, read as an own property, so an id such as `constructor` never picks up an inherited one. */
export function filterValue(values: Record<string, unknown>, id: string): unknown {
    return Object.hasOwn(values, id) ? values[id] : undefined
}

/** The filters that have a value, in the dashboard's order. A value left over from a removed filter is dropped. */
export function appliedFilters(filters: SavedFilter[], values: Record<string, unknown>): AppliedFilter[] {
    return filters.flatMap(({ id, type, config }) => {
        // Documents saved before the id was reserved can hold a filter whose value would be the time range.
        const value = id === TIME_FILTER_ID ? undefined : filterValue(values, id)
        return value === undefined ? [] : [{ id, type, config, value }]
    })
}

/** Filters with a value first, otherwise in their saved order, so what applies stays in view when a row overflows. */
export function activeFirst(filters: SavedFilter[], values: Record<string, unknown>): SavedFilter[] {
    return [...filters].sort(
        (a, b) => Number(filterValue(values, b.id) !== undefined) - Number(filterValue(values, a.id) !== undefined)
    )
}

/** The viewer's picked time range and a way to change it, for a panel that drives the range. Undefined without a picker. */
export function useTimeFilter():
    | { value: TimeRange | undefined; onChange: (time: TimeRange | undefined) => void; timezone?: string }
    | undefined {
    const { filters } = useContext(FilterControlsContext)
    if (!filters?.time) {
        return undefined
    }
    return {
        value: pickedTime(filters.values),
        onChange: (time) => setTime(filters.onValueChange, time),
        timezone: filters.time.timezone,
    }
}

/** The values without any saved filter's value that its filter type would reject, such as one from an edited URL. */
export function validFilterValues(
    values: Record<string, unknown>,
    saved: SavedFilter[],
    types: FilterSpec[]
): Record<string, unknown> {
    const valid = { ...values }
    for (const { id, type } of saved) {
        const value = filterValue(values, id)
        const spec = findFilterType(types, type)
        if (id !== TIME_FILTER_ID && value !== undefined && spec && !spec.valueSchema.safeParse(value).success) {
            delete valid[id]
        }
    }
    return valid
}
