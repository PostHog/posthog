import type { Dashboard, SavedFilter } from '../dashboard/document/dashboardTypes'

/** Edits to which filters a dashboard has. A filter's value is not an edit: each viewer picks their own. */
export type FilterEdit =
    | { edit: 'setShowFilterBar'; shown: boolean }
    | { edit: 'addFilter'; filter: Omit<SavedFilter, 'id'> }
    | { edit: 'removeFilter'; id: string }
    /** Changes a filter's settings. Viewers keep their value only while the new config still accepts it. */
    | { edit: 'updateFilter'; id: string; label?: string; config: unknown }
    /** Locks the filter to `value` for viewers who can't edit. Left out, it unlocks the filter. */
    | { edit: 'setFilterLocked'; id: string; value?: unknown }
    | { edit: 'setFilterPlacement'; id: string; placement: 'bar' | 'menu' }

// Random rather than counted: a viewer's value is kept by id, so a reused id would hand a removed filter's value to
// the filter added after it.
function newFilterId(filters: SavedFilter[]): string {
    const taken = new Set(filters.map((filter) => filter.id))
    let id: string
    do {
        id = `filter-${Math.random().toString(36).slice(2, 10)}`
    } while (taken.has(id))
    return id
}

export function applyFilterEdit(dashboard: Dashboard, edit: FilterEdit): Dashboard {
    const filters = dashboard.filters ?? []
    switch (edit.edit) {
        case 'setShowFilterBar':
            return { ...dashboard, showFilterBar: edit.shown }
        case 'addFilter':
            return { ...dashboard, filters: [...filters, { ...edit.filter, id: newFilterId(filters) }] }
        case 'removeFilter':
            return { ...dashboard, filters: filters.filter((filter) => filter.id !== edit.id) }
        case 'updateFilter':
            return {
                ...dashboard,
                filters: filters.map((filter) =>
                    filter.id === edit.id
                        ? { ...filter, config: edit.config, ...(edit.label !== undefined ? { label: edit.label } : {}) }
                        : filter
                ),
            }
        case 'setFilterPlacement':
            return {
                ...dashboard,
                filters: filters.map((filter) =>
                    filter.id === edit.id ? { ...filter, placement: edit.placement } : filter
                ),
            }
        case 'setFilterLocked':
            return {
                ...dashboard,
                filters: filters.map((filter) => {
                    if (filter.id !== edit.id) {
                        return filter
                    }
                    const { locked: _locked, value: _value, ...unlocked } = filter
                    return edit.value === undefined ? unlocked : { ...unlocked, locked: true, value: edit.value }
                }),
            }
    }
}
