import { useContext, useMemo } from 'react'
import { z } from 'zod'

import type { DashboardFilter, SavedFilter } from '../../dashboard/document/dashboardTypes'
import { FilterControlsContext, filterValue } from '../filtersContext'
import type { FilterSpec } from '../filterSpec'
import type { FiltersController } from '../useFiltersController'
import { type TimeRange, timeRangeSchema } from './timeRangeSchema'

/**
 * The time range is a kind of filter, and a dashboard holds at most one. Its range reaches panels as their time rather
 * than as an applied filter. `TIME_FILTER_TYPE` in a chart's `ignoredFilterTypes` keeps the chart on its own saved range.
 */
export const TIME_FILTER_TYPE = 'time'

export type TimeFilterConfig = {
    /** The range every panel without its own runs on until a viewer picks one. Left out, each panel keeps its own. */
    default?: TimeRange
}

export const timeFilterConfigSchema = z.strictObject({ default: timeRangeSchema.optional() })

export const TIME_FILTER_SPEC: FilterSpec<TimeFilterConfig> = {
    type: TIME_FILTER_TYPE,
    addFilterOptions: [
        { label: 'Time range', create: () => ({ type: TIME_FILTER_TYPE, label: 'Time range', config: {} }) },
    ],
    configSchema: timeFilterConfigSchema,
    valueSchema: timeRangeSchema,
    // A panel runs on one range, so a dashboard holds one time filter.
    fieldOf: () => TIME_FILTER_TYPE,
    pinned: true,
}

export function timeFilter(defaultTime?: TimeRange): DashboardFilter<TimeFilterConfig> {
    return {
        id: 'time',
        type: TIME_FILTER_TYPE,
        label: 'Time range',
        config: defaultTime ? { default: defaultTime } : {},
    }
}

export function savedTimeFilter(saved: SavedFilter[] | undefined): SavedFilter | undefined {
    return saved?.find((filter) => filter.type === TIME_FILTER_TYPE)
}

/** The saved default range, which applies on any host, even one with no picker for viewers to change it. */
export function defaultTime(saved: SavedFilter[] | undefined): TimeRange | undefined {
    const parsed = timeFilterConfigSchema.safeParse(savedTimeFilter(saved)?.config)
    return parsed.success ? parsed.data.default : undefined
}

export function parseTimeRange(value: unknown): TimeRange | undefined {
    const parsed = timeRangeSchema.safeParse(value)
    return parsed.success ? parsed.data : undefined
}

export function pickableTimeFilterId(
    filters: FiltersController | undefined,
    saved: SavedFilter[] | undefined
): string | undefined {
    const timeFilter = savedTimeFilter(saved)
    return timeFilter && filters?.kinds.some((kind) => kind.type === TIME_FILTER_TYPE) ? timeFilter.id : undefined
}

/** The viewer's picked time range and a way to change it, for a panel that drives the range. Undefined without a picker, or when the range is locked for this viewer. */
export function useTimeFilter():
    | { value: TimeRange | undefined; onChange: (time: TimeRange | undefined) => void }
    | undefined {
    const { filters, saved, canChangeLocked } = useContext(FilterControlsContext)
    return useMemo(() => {
        const id = pickableTimeFilterId(filters, saved)
        if (!filters || !id || (savedTimeFilter(saved)?.locked && !canChangeLocked)) {
            return undefined
        }
        return {
            value: parseTimeRange(filterValue(filters.values, id)),
            onChange: (range: TimeRange | undefined) => filters.onValueChange(id, range),
        }
    }, [filters, saved, canChangeLocked])
}
