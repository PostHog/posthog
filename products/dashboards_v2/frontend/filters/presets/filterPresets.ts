import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import { clearedValue, filterValue } from '../filtersContext'
import { type FilterSpec, filterField, findFilterOn } from '../filterSpec'
import { TIME_FILTER_TYPE } from '../time/timeFilterSpec'

/**
 * A named set of filter values, such as "Paid traffic", that a viewer applies in one pick. The host supplies them, so
 * each product ships its own. Applying one replaces every filter's value and never edits the board.
 */
export type FilterPreset = {
    key: string
    label: string
    /** Each filter the preset sets and its value. A board's own filter on the same field is reused. */
    filters: { filter: Omit<SavedFilter, 'id'>; value: unknown }[]
}

/** Ids of filters that come from a preset rather than the board, so the bar never offers to edit or remove them. */
const PRESET_FILTER_PREFIX = 'preset:'

export function isPresetFilter(id: string): boolean {
    return id.startsWith(PRESET_FILTER_PREFIX)
}

/**
 * The filters presets need that the board doesn't have, so a viewer can apply a preset without editing the board.
 * The id comes from the field, so a value in a shared URL still finds its filter after the host reorders its presets.
 */
export function presetFilters(presets: FilterPreset[], saved: SavedFilter[], kinds: FilterSpec[]): SavedFilter[] {
    const added: SavedFilter[] = []
    for (const preset of presets) {
        for (const { filter } of preset.filters) {
            if (!findFilterOn(saved, filter, kinds) && !findFilterOn(added, filter, kinds)) {
                added.push({ ...filter, id: `${PRESET_FILTER_PREFIX}${filterField(filter, kinds)}` })
            }
        }
    }
    return added
}

/**
 * Every value the preset changes: its own value where it sets one, otherwise cleared. The date range is kept unless
 * the preset sets it, so picking a preset never resets the period a viewer is looking at. A locked filter is left out
 * unless the person can change locked filters.
 */
export function presetValues(
    preset: FilterPreset,
    filters: SavedFilter[],
    kinds: FilterSpec[],
    canChangeLocked = false
): Record<string, unknown> {
    // No prototype, so a filter id such as `__proto__` is stored as its own entry.
    const values: Record<string, unknown> = Object.create(null)
    for (const filter of filters) {
        if (filter.locked && !canChangeLocked) {
            continue
        }
        const field = filterField(filter, kinds)
        const entry = preset.filters.find((candidate) => filterField(candidate.filter, kinds) === field)
        if (entry) {
            values[filter.id] = entry.value
        } else if (filter.type !== TIME_FILTER_TYPE) {
            values[filter.id] = clearedValue(filter, kinds)
        }
    }
    return values
}

/** The preset whose values match the current ones, so the menu can name it. */
export function appliedPreset(
    presets: FilterPreset[],
    filters: SavedFilter[],
    values: Record<string, unknown>,
    kinds: FilterSpec[],
    canChangeLocked = false
): FilterPreset | undefined {
    return presets.find((preset) =>
        Object.entries(presetValues(preset, filters, kinds, canChangeLocked)).every(
            ([id, value]) => JSON.stringify(value) === JSON.stringify(filterValue(values, id))
        )
    )
}
