import './PropertyFilterPicker.css'

import { useCallback, useState } from 'react'

import { ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import type { FilterPickerProps } from '../filterDefinition'
import { FieldSearch } from '../pickers/FieldSearch'
import {
    type FeaturedProperty,
    PROPERTY_FILTER_TYPE,
    type PropertyFilterConfig,
    type PropertyFilterSource,
} from './propertyFilterSpec'

const PROPERTY_TYPES = [
    { value: 'all', label: 'All' },
    { value: 'event', label: 'Event properties' },
    { value: 'person', label: 'Person properties' },
] as const

export type PropertySearch = {
    label: string
    load: (search: string, signal: AbortSignal) => Promise<FeaturedProperty[]>
}

export function PropertyFilterPicker({
    search,
    filters,
    onPick,
}: FilterPickerProps<PropertyFilterConfig> & { search: PropertySearch }): JSX.Element {
    const [sourceFilter, setSourceFilter] = useState<PropertyFilterSource | 'all'>('all')
    const load = useCallback(
        async (term: string, signal: AbortSignal) =>
            (await search.load(term, signal)).flatMap(({ key, label, source = 'event' }) => {
                const alreadyAdded = filters.some((filter) => {
                    if (filter.type !== PROPERTY_FILTER_TYPE) {
                        return false
                    }
                    const config = filter.config as Partial<PropertyFilterConfig> | null
                    return config?.key === key && config?.source === source
                })
                return alreadyAdded
                    ? []
                    : [
                          {
                              id: `${source}:${key}`,
                              key,
                              label,
                              source,
                              detail: source === 'event' ? 'Event property' : 'Person property',
                          },
                      ]
            }),
        [filters, search]
    )
    return (
        <FieldSearch
            load={load}
            placeholder="Search properties"
            filterOption={({ source }) => sourceFilter === 'all' || source === sourceFilter}
            controls={
                <ToggleGroup
                    aria-label="Property type"
                    className="PropertyFilterPicker__types"
                    variant="outline"
                    size="sm"
                    value={[sourceFilter]}
                    onValueChange={(values: string[]) => {
                        const next = PROPERTY_TYPES.find(({ value }) => value === values[0])
                        if (next) {
                            setSourceFilter(next.value)
                        }
                    }}
                >
                    {PROPERTY_TYPES.map(({ value, label }) => (
                        <ToggleGroupItem key={value} value={value} nativeButton>
                            {label}
                        </ToggleGroupItem>
                    ))}
                </ToggleGroup>
            }
            onPick={({ key, label, source = 'event' }) =>
                onPick({ type: PROPERTY_FILTER_TYPE, label, config: { key, source } })
            }
        />
    )
}
