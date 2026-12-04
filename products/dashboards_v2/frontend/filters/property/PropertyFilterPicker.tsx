import type { FilterPickerProps } from '../filterDefinition'
import { FieldSearch } from '../pickers/FieldSearch'
import type { TaxonomyKind, TaxonomyValuesLoader } from '../pickers/taxonomy'
import { TaxonomyPicker, type TaxonomyPickerVariant } from '../pickers/TaxonomyPicker'
import {
    type FeaturedProperty,
    PROPERTY_FILTER_TYPE,
    type PropertyFilterConfig,
    type PropertyFilterSource,
} from './propertyFilterSpec'

export type PropertySearch = {
    label: string
    load: (search: string, signal: AbortSignal) => Promise<FeaturedProperty[]>
    /** Each kind's id is the source its properties filter on. */
    taxonomy?: {
        kinds: TaxonomyKind[]
        /** Read when the picker opens, so a host can switch looks without a reload. */
        variant?: () => TaxonomyPickerVariant
        values?: TaxonomyValuesLoader
        namespace?: () => string
    }
}

export function PropertyFilterPicker({
    search,
    onPick,
}: FilterPickerProps<PropertyFilterConfig> & { search: PropertySearch }): JSX.Element {
    const { taxonomy } = search
    if (taxonomy) {
        const namespace = taxonomy.namespace?.() ?? 'default'
        return (
            <TaxonomyPicker
                kinds={taxonomy.kinds}
                variant={taxonomy.variant?.()}
                loadValues={taxonomy.values}
                namespace={namespace}
                recentStorageKey={`dashboards-v2-recent-properties-${namespace}`}
                placeholder="Search properties"
                onPick={({ kind, item }) =>
                    onPick({
                        type: PROPERTY_FILTER_TYPE,
                        label: item.label,
                        config: { key: item.key, source: kind as PropertyFilterSource },
                    })
                }
            />
        )
    }
    return (
        <FieldSearch
            load={search.load}
            placeholder="Search properties"
            onPick={({ key, label, source = 'event' }) =>
                onPick({ type: PROPERTY_FILTER_TYPE, label, config: { key, source } })
            }
        />
    )
}
