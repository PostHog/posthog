import type { z } from 'zod'

import type { DashboardFilter, SavedFilter } from '../dashboard/document/dashboardTypes'
import { parseOnce } from '../schema/parseOnce'

export type AddFilterOption<Config = unknown> = {
    label: string
    create: () => Omit<DashboardFilter<Config>, 'id'>
}

/**
 * Everything about a kind of filter except how its control renders. It is plain data with no React, so code outside
 * the browser can load it, such as `validateDashboard`.
 */
export type FilterSpec<Config = unknown> = {
    type: string
    addFilterOptions: AddFilterOption<Config>[]
    pickerLabel?: string
    configSchema: z.ZodType<Config>
    /** The shape of a picked value, checked where a document saves one, such as a chart's `filterOverrides`. */
    valueSchema: z.ZodType<unknown>
    /**
     * Names what a filter narrows, such as a select filter's `key`. A dashboard holds one filter per field, so a second
     * one never leaves its meaning unclear. Left out, two filters are the same field when their configs are equal.
     */
    fieldOf?(config: Config): string
    /** The value a filter has until a viewer picks one, such as a variable's saved default. */
    defaultValue?(config: Config): unknown
    /** The value that clears a filter with a default, so the default doesn't come back. */
    clearedValue?(config: Config): unknown
    /** Draws the filter in the filter row itself rather than in the list of filters, such as the time range. */
    pinned?: boolean
    /** A dashboard input, such as a variable: it shows on the bar until unpinned, where other filters need pinning. */
    input?: boolean
    /** The heading the add menu lists this kind under, apart from the filters that narrow panels, such as `Time`. */
    addMenuGroup?: string
    /** Splits the panels rather than narrowing them, such as a breakdown, so lists group it apart. */
    splits?: boolean
}

export function hasFilterOn(
    filters: Omit<SavedFilter, 'id'>[],
    filter: Omit<SavedFilter, 'id'>,
    kinds: FilterSpec[]
): boolean {
    return findFilterOn(filters, filter, kinds) !== undefined
}

/** The filter that narrows the same field as `filter`, such as a board's own filter on a field a preset sets. */
export function findFilterOn<T extends Omit<SavedFilter, 'id'>>(
    filters: T[],
    filter: Omit<SavedFilter, 'id'>,
    kinds: FilterSpec[]
): T | undefined {
    const field = filterField(filter, kinds)
    return filters.find((existing) => filterField(existing, kinds) === field)
}

/** One string per field a filter narrows, the same for every filter on that field. */
export function filterField(filter: Omit<SavedFilter, 'id'>, kinds: FilterSpec[]): string {
    const spec = findFilterKind(kinds, filter.type)
    // A saved document can hold a config its kind rejects, which the filter bar shows as invalid rather than crashing.
    const parsed = spec?.fieldOf ? parseOnce(spec.configSchema, filter.config) : undefined
    return `${filter.type}:${spec?.fieldOf && parsed?.success ? spec.fieldOf(parsed.data) : JSON.stringify(filter.config)}`
}

export function findFilterKind<T extends FilterSpec>(kinds: T[], type: string): T | undefined {
    return kinds.find((candidate) => candidate.type === type)
}
