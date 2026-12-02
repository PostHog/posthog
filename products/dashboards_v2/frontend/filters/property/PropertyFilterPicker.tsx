import { useCallback } from 'react'

import type { FilterPickerProps } from '../filterDefinition'
import { FieldSearch } from '../pickers/FieldSearch'
import { type FeaturedProperty, PROPERTY_FILTER_TYPE, type PropertyFilterConfig } from './propertyFilterSpec'

export type PropertySearch = {
    label: string
    load: (search: string, signal: AbortSignal) => Promise<FeaturedProperty[]>
}

export function PropertyFilterPicker({
    search,
    filters,
    onPick,
}: FilterPickerProps<PropertyFilterConfig> & { search: PropertySearch }): JSX.Element {
    const load = useCallback(
        async (term: string, signal: AbortSignal) =>
            (await search.load(term, signal)).filter(
                ({ key, source = 'event' }) =>
                    !filters.some((filter) => {
                        if (filter.type !== PROPERTY_FILTER_TYPE) {
                            return false
                        }
                        const config = filter.config as Partial<PropertyFilterConfig> | null
                        return config?.key === key && config?.source === source
                    })
            ),
        [filters, search]
    )
    return (
        <FieldSearch
            load={load}
            placeholder="Search properties"
            onPick={({ key, label, source = 'event' }) =>
                onPick({ type: PROPERTY_FILTER_TYPE, label, config: { key, source } })
            }
        />
    )
}
