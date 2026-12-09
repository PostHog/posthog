import { PropertyOperator } from '~/types'

import type { FilterPickerProps } from '../filterDefinition'
import { FieldSearch } from '../pickers/FieldSearch'
import type { TaxonomyPick, TaxonomySearch } from '../pickers/taxonomy'
import { TaxonomyPicker } from '../pickers/TaxonomyPicker'
import { PropertyBuilder } from './PropertyBuilder'
import {
    type FeaturedProperty,
    PROPERTY_FILTER_TYPE,
    type PropertyFilterConfig,
    type PropertyFilterSource,
    type PropertyFilterValue,
    type PropertyValues,
} from './propertyFilterSpec'

export type PropertySearch = {
    label: string
    load: (search: string, signal: AbortSignal) => Promise<FeaturedProperty[]>
    /** Each kind's id is the source its properties filter on. */
    taxonomy?: TaxonomySearch
}

export function PropertyFilterPicker({
    search,
    values,
    onPick,
}: FilterPickerProps<PropertyFilterConfig, PropertyFilterValue> & {
    search: PropertySearch
    values?: PropertyValues
}): JSX.Element {
    const { taxonomy } = search
    if (taxonomy) {
        const namespace = taxonomy.namespace?.() ?? 'default'
        const filterOf = ({ kind, item }: TaxonomyPick): Parameters<typeof onPick>[0] => ({
            type: PROPERTY_FILTER_TYPE,
            label: item.label,
            config: { key: item.key, source: kind as PropertyFilterSource },
        })
        return (
            <TaxonomyPicker
                kinds={taxonomy.kinds}
                variant={taxonomy.variant?.() ?? 'split'}
                loadValues={taxonomy.values}
                namespace={namespace}
                recentStorageKey={`dashboards-v2-recent-properties-${namespace}`}
                placeholder="Search properties or values"
                onPick={(pick) => onPick(filterOf(pick))}
                onPickValue={(pick, value) =>
                    onPick(filterOf(pick), [{ operator: PropertyOperator.Exact, value: [value] }])
                }
                pickLabel={({ kind }) => (kind === 'cohort' ? 'Filter to this cohort' : 'Pick values…')}
                renderPicked={(pick, back) => {
                    if (pick.kind === 'cohort') {
                        return null
                    }
                    const filter = filterOf(pick)
                    return (
                        <PropertyBuilder
                            label={pick.item.label}
                            kindLabel={taxonomy.kinds.find((kind) => kind.id === pick.kind)?.shortLabel}
                            config={filter.config}
                            values={values}
                            onBack={back}
                            onAdd={(value) => onPick(filter, value)}
                        />
                    )
                }}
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
