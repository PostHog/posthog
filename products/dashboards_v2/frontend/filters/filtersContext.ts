import { createContext } from 'react'

import type { SavedFilter } from '../dashboard/document/dashboardTypes'
import { parseOnce } from '../schema/parseOnce'
import { type FilterSpec, findFilterKind } from './filterSpec'
import { type TimeRange } from './time/timeRangeSchema'
import type { FiltersController } from './useFiltersController'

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
    /** Whether the viewer can change a locked filter. A viewer can't, so a control that would change one stays off. */
    canChangeLocked?: boolean
}

/** A filter's value, read as an own property, so an id such as `constructor` never picks up an inherited one. */
export function filterValue(values: Record<string, unknown>, id: string): unknown {
    return Object.hasOwn(values, id) ? values[id] : undefined
}

/** The filters that have a value, in the dashboard's order. A value left over from a removed filter is dropped. */
export function appliedFilters(filters: SavedFilter[], values: Record<string, unknown>): AppliedFilter[] {
    return filters.flatMap(({ id, type, config }) => {
        const value = filterValue(values, id)
        return value === undefined ? [] : [{ id, type, config, value }]
    })
}

/** Filters with a value first, otherwise in their saved order, so what applies stays in view when a row overflows. */
export function activeFirst(filters: SavedFilter[], values: Record<string, unknown>): SavedFilter[] {
    return [...filters].sort(
        (a, b) => Number(filterValue(values, b.id) !== undefined) - Number(filterValue(values, a.id) !== undefined)
    )
}

/**
 * The values with each locked filter's saved value. A viewer always gets it; an editor gets it until they pick their
 * own, so they can try another value before locking that one instead.
 */
export function withLockedValues(
    values: Record<string, unknown>,
    saved: SavedFilter[],
    canEdit: boolean
): Record<string, unknown> {
    const locked = Object.fromEntries(
        saved.filter((filter) => filter.locked && filter.value !== undefined).map((filter) => [filter.id, filter.value])
    )
    return canEdit ? { ...locked, ...values } : { ...values, ...locked }
}

/** The values with each filter's default where a viewer has picked nothing. */
export function withDefaultValues(
    values: Record<string, unknown>,
    saved: SavedFilter[],
    kinds: FilterSpec[]
): Record<string, unknown> {
    const next = { ...values }
    for (const { id, type, config } of saved) {
        const spec = findFilterKind(kinds, type)
        if (!spec?.defaultValue || filterValue(values, id) !== undefined) {
            continue
        }
        const parsed = parseOnce(spec.configSchema, config)
        const fallback = parsed.success ? spec.defaultValue(parsed.data) : undefined
        if (fallback !== undefined) {
            next[id] = fallback
        }
    }
    return next
}

/** What clearing a filter stores: nothing, or an empty value when the filter has a default. */
export function clearedValue(filter: SavedFilter, kinds: FilterSpec[]): unknown {
    const spec = findFilterKind(kinds, filter.type)
    if (!spec?.clearedValue) {
        return undefined
    }
    const parsed = parseOnce(spec.configSchema, filter.config)
    return parsed.success ? spec.clearedValue(parsed.data) : undefined
}

/** The values without any saved filter's value that its filter type would reject, such as one from an edited URL. */
export function validFilterValues(
    values: Record<string, unknown>,
    saved: SavedFilter[],
    kinds: FilterSpec[]
): Record<string, unknown> {
    const valid = { ...values }
    for (const { id, type } of saved) {
        const value = filterValue(values, id)
        const spec = findFilterKind(kinds, type)
        if (value !== undefined && spec && !spec.valueSchema.safeParse(value).success) {
            delete valid[id]
        }
    }
    return valid
}

export function withFilterValue(values: Record<string, unknown>, id: string, value: unknown): Record<string, unknown> {
    const { [id]: _, ...rest } = values
    return value === undefined ? rest : { ...rest, [id]: value }
}
