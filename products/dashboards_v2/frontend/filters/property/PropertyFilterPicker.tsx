import { useCallback } from 'react'

import type { FilterPickerProps } from '../filterDefinition'
import { FieldSearch } from '../pickers/FieldSearch'
import {
    type FeaturedProperty,
    PROPERTY_FILTER_TYPE,
    type PropertyFilterConfig,
    type PropertyFilterSource,
    propertyConfig,
    propertyField,
} from './propertyFilterSpec'

const SOURCE_SECTIONS: Record<PropertyFilterSource, string> = {
    event: 'Event properties',
    person: 'Person properties',
    session: 'Session properties',
    group: 'Group properties',
    cohort: 'Cohorts',
}

export type PropertySearch = {
    label: string
    load: (search: string, signal: AbortSignal) => Promise<FeaturedProperty[]>
}

type PropertyOption = FeaturedProperty & { id: string; config: PropertyFilterConfig }

export function PropertyFilterPicker({
    search,
    filters,
    onPick,
}: FilterPickerProps<PropertyFilterConfig> & { search: PropertySearch }): JSX.Element {
    const load = useCallback(
        async (term: string, signal: AbortSignal): Promise<PropertyOption[]> => {
            const added = new Set(
                filters.flatMap((filter) =>
                    filter.type === PROPERTY_FILTER_TYPE ? [propertyField(filter.config as PropertyFilterConfig)] : []
                )
            )
            return (await search.load(term, signal)).flatMap((property) => {
                const config = propertyConfig(property.key, property.source ?? 'event', property.groupTypeIndex)
                const id = propertyField(config)
                if (added.has(id)) {
                    return []
                }
                // A cohort's key is its id, which means nothing in the list, so the row shows only its name.
                return [{ ...property, key: config.source === 'cohort' ? property.label : property.key, id, config }]
            })
        },
        [filters, search]
    )
    return (
        <FieldSearch
            load={load}
            placeholder="Search properties and cohorts"
            groupOf={({ section, config }) => section ?? SOURCE_SECTIONS[config.source]}
            onPick={({ label, config }) => onPick({ type: PROPERTY_FILTER_TYPE, label, config })}
        />
    )
}
