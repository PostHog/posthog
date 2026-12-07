import { useContext, useMemo } from 'react'
import { z } from 'zod'

import { BREAKDOWN_FILTER_TYPE } from '../filters/breakdown/breakdownFilterSpec'
import { type AppliedFilter, FilterControlsContext, FiltersContext } from '../filters/filtersContext'
import { type FilterSpec, findFilterKind } from '../filters/filterSpec'
import { TIME_FILTER_TYPE, parseTimeRange } from '../filters/time/timeFilterSpec'
import { type TimeRange, timeRangeSchema } from '../filters/time/timeRangeSchema'
import type { SavedPanelFilter } from '../panels/core/panelSpec'

export type PanelFilterOverrides = {
    replace?: boolean
    values: { type: string; config: Record<string, unknown>; value: unknown }[]
}

/** How a panel that runs queries takes the filters around it. A panel type spreads these into its config. */
export type PanelFiltersConfig = {
    /** Kinds of filter around the panel that it ignores, such as `breakdown` on a single number. */
    ignoredFilterTypes?: string[]
    /**
     * Filters the panel always applies. They stack onto the filters around it, or replace them with `replace`. A
     * `time` entry's value is the panel's own range, which wins over the range around it.
     */
    filterOverrides?: PanelFilterOverrides
}

const MAX_FILTER_OVERRIDES = 20

/** The schema fields of `PanelFiltersConfig`, to spread into a panel type's `configSchema`. */
export const panelFiltersConfigShape = {
    ignoredFilterTypes: z.array(z.string().min(1)).optional(),
    filterOverrides: z
        .strictObject({
            replace: z.boolean().optional(),
            // Each kind checks its own config and value. Here a saved board is only kept from handing query code a
            // config it cannot read, or a list that floods every query's request.
            values: z
                .array(
                    z.strictObject({
                        type: z.string().min(1),
                        config: z.record(z.string(), z.unknown()),
                        value: z.unknown(),
                    })
                )
                // Room for the one time range, so an oversized list is rejected before each entry is checked.
                .max(MAX_FILTER_OVERRIDES + 1)
                // Room for the one time range, so an oversized list is rejected before each entry is checked.
                .max(MAX_FILTER_OVERRIDES + 1)
                // The range needs no time kind on the host, so it is checked here rather than by `savedOverrideFilters`.
                .superRefine((values, context) => {
                    const times = values.flatMap((filter, index) => (filter.type === TIME_FILTER_TYPE ? [index] : []))
                    // The range is not counted, so a board saved with a full list and a legacy range still loads.
                    if (values.length - times.length > MAX_FILTER_OVERRIDES) {
                        context.addIssue({
                            code: 'custom',
                            message: `A panel takes at most ${MAX_FILTER_OVERRIDES} filters.`,
                        })
                    }
                    if (times.length > 1) {
                        context.addIssue({ code: 'custom', message: 'A panel takes one time range.', path: [times[1]] })
                    }
                    times.forEach((index) => {
                        if (!timeRangeSchema.safeParse(values[index].value).success) {
                            context.addIssue({ code: 'custom', message: 'Not a time range.', path: [index, 'value'] })
                        }
                    })
                }),
        })
        .optional(),
}

/** A panel type's `savedFilters`, so `validateDashboard` checks each override against its kind. */
export function savedOverrideFilters(config: PanelFiltersConfig): SavedPanelFilter[] {
    return (config.filterOverrides?.values ?? []).flatMap((filter, index) =>
        filter.type === TIME_FILTER_TYPE ? [] : [{ path: `filterOverrides.values[${index}]`, ...filter }]
    )
}

/** The panel's own range: the value of its `time` override, which needs no filter kind on the host. */
export function ownTime(own: PanelFilterOverrides | undefined): TimeRange | undefined {
    return parseTimeRange(own?.values.find((filter) => filter.type === TIME_FILTER_TYPE)?.value)
}

/** The overrides with the panel's range set to `time`, or cleared when it is undefined. */
export function withOwnTime(
    own: PanelFilterOverrides | undefined,
    time: TimeRange | undefined
): PanelFilterOverrides | undefined {
    const values = (own?.values ?? []).filter((filter) => filter.type !== TIME_FILTER_TYPE)
    const next = time ? [...values, { type: TIME_FILTER_TYPE, config: {}, value: time }] : values
    return next.length > 0 || own?.replace ? { ...own, values: next } : undefined
}

// A saved board is not checked filter by filter when it loads, so an override no kind accepts is dropped where it
// applies. A host with no filter kinds accepts none, so nothing unchecked ever reaches a query.
function acceptsOverride(kinds: FilterSpec[], filter: PanelFilterOverrides['values'][number]): boolean {
    if (filter.type === TIME_FILTER_TYPE) {
        return !!parseTimeRange(filter.value)
    }
    const kind = findFilterKind(kinds, filter.type)
    return (
        !!kind && kind.configSchema.safeParse(filter.config).success && kind.valueSchema.safeParse(filter.value).success
    )
}

/** How many of a panel's own filters `panelFilters` drops because no kind in `kinds` accepts them. */
export function rejectedOverrideCount(own: PanelFilterOverrides | undefined, kinds: FilterSpec[] | undefined): number {
    return (own?.values ?? []).filter((filter) => !acceptsOverride(kinds ?? [], filter)).length
}

/** The filters a panel applies: the ones around it with its own on top, less the kinds it ignores. */
export function panelFilters(
    surrounding: AppliedFilter[],
    own: PanelFilterOverrides | undefined,
    ignoredTypes: string[],
    kinds?: FilterSpec[]
): AppliedFilter[] {
    // The range reaches the query as its time, not as an applied filter.
    const accepted = (own?.values ?? []).filter(
        (filter) => filter.type !== TIME_FILTER_TYPE && acceptsOverride(kinds ?? [], filter)
    )
    const owned = accepted.map(({ type, config, value }, index) => ({
        id: `panel-${index}`,
        type,
        config,
        value,
    }))
    // A query takes one breakdown, so the panel's own wins over the dashboard's.
    const ownsBreakdown = owned.some((filter) => filter.type === BREAKDOWN_FILTER_TYPE)
    const kept = surrounding.filter((filter) => !(ownsBreakdown && filter.type === BREAKDOWN_FILTER_TYPE))
    const combined = own?.replace ? owned : [...kept, ...owned]
    return combined.filter((filter) => !ignoredTypes.includes(filter.type))
}

export type UsedPanelFilters = {
    time: TimeRange | undefined
    filters: AppliedFilter[]
    /** True when the panel runs on its own range or none, so the surrounding range doesn't reach it. */
    ownsTime: boolean
    /** How many of the panel's own filters no kind accepts, to warn about on the tile. */
    rejectedOverrides: number
}

/**
 * The time range and filters a panel's queries run with. `ignoredTypes` adds kinds the panel type itself can't use,
 * on top of the ones its config ignores.
 */
export function usePanelFilters(config: PanelFiltersConfig, ignoredTypes: string[] = []): UsedPanelFilters {
    const { time: surroundingTime, filters: surrounding } = useContext(FiltersContext)
    const kinds = useContext(FilterControlsContext).filters?.kinds
    const ignoredKey = JSON.stringify([...(config.ignoredFilterTypes ?? []), ...ignoredTypes])
    const ignored = useMemo(() => JSON.parse(ignoredKey) as string[], [ignoredKey])
    const filters = useMemo(
        () => panelFilters(surrounding, config.filterOverrides, ignored, kinds),
        [surrounding, config.filterOverrides, ignored, kinds]
    )
    const rejectedOverrides = useMemo(
        () => rejectedOverrideCount(config.filterOverrides, kinds),
        [config.filterOverrides, kinds]
    )
    const ignoresTime = ignored.includes(TIME_FILTER_TYPE)
    const own = ownTime(config.filterOverrides)
    return {
        time: own ?? (ignoresTime ? undefined : surroundingTime),
        filters,
        ownsTime: !!own || ignoresTime,
        rejectedOverrides,
    }
}
