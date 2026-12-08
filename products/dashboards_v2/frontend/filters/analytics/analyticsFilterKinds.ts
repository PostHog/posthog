import { createElement } from 'react'

import { ApiConfig } from 'lib/api'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { eventsValuesRetrieve, propertyDefinitionsList } from '~/generated/core/api'
import { PropertyDefinitionsListType } from '~/generated/core/api.schemas'
import { performQuery } from '~/queries/query'
import { type HogQLQuery, NodeKind } from '~/queries/schema/schema-general'
import { getCoreFilterDefinition } from '~/taxonomy/helpers'

import { BreakdownFilter, type BreakdownSearch } from '../breakdown/BreakdownFilter'
import {
    type BreakdownFilterConfig,
    type BreakdownFilterValue,
    breakdownFilterSpec,
} from '../breakdown/breakdownFilterSpec'
import { CompareFilter } from '../compare/CompareFilter'
import { COMPARE_FILTER_SPEC, type CompareFilterConfig, type CompareTo } from '../compare/compareFilterSpec'
import { type FilterControlProps, type FilterDefinition, defineFilter } from '../filterDefinition'
import { createPropertyFilter } from '../property/createPropertyFilter'
import type { FeaturedProperty, PropertyValues } from '../property/propertyFilterSpec'
import { createTimeFilter } from '../time/createTimeFilter'
import { createVariableFilter } from '../variable/createVariableFilter'
import type { VariableOptionsLoader } from '../variable/VariableFilter'
import { BREAKDOWN_KINDS, PROPERTY_KINDS, loadPropertyValues, pickerVariant } from './propertySuggestions'

/**
 * Recent values of an event property. Other sources get no suggestions, so their values are typed. The API can answer
 * from a stale cache while it refreshes in the background, which `refreshing` passes on.
 */
const eventPropertyValues: PropertyValues = ({ key, source }) =>
    source === 'event'
        ? async (search, signal) => {
              const response = await eventsValuesRetrieve(
                  String(ApiConfig.getCurrentProjectId()),
                  { key, value: search || undefined },
                  { signal }
              )
              return {
                  options: response.results.map(({ name, count }) => ({ value: name, count })),
                  refreshing: response.refreshing,
              }
          }
        : undefined

const LIMIT = 30

function propertyLabel(key: string, source: string): string {
    const group =
        source === 'person' ? TaxonomicFilterGroupType.PersonProperties : TaxonomicFilterGroupType.EventProperties
    return getCoreFilterDefinition(key, group)?.label ?? key
}

/** The project's event and person properties whose name matches. A name both have is listed twice, labeled by source. */
async function searchProjectProperties(search: string, signal: AbortSignal): Promise<FeaturedProperty[]> {
    const projectId = String(ApiConfig.getCurrentProjectId())
    const [events, persons] = await Promise.all(
        [PropertyDefinitionsListType.Event, PropertyDefinitionsListType.Person].map((type) =>
            propertyDefinitionsList(projectId, { type, search, limit: LIMIT, exclude_hidden: true }, { signal })
        )
    )
    const eventNames = events.results.map((property) => property.name)
    const personNames = persons.results.map((property) => property.name)
    const shared = new Set(eventNames.filter((name) => personNames.includes(name)))
    const pick = (names: string[], source: 'event' | 'person'): FeaturedProperty[] =>
        names.map((key) => {
            const label = propertyLabel(key, source)
            return { key, source, label: shared.has(key) ? `${label} (${source})` : label }
        })
    return [...pick(eventNames, 'event'), ...pick(personNames, 'person')]
}

const PROPERTY_FILTER = createPropertyFilter({
    featured: [
        { key: '$browser', label: 'Browser' },
        { key: '$os', label: 'OS' },
        { key: '$device_type', label: 'Device type' },
        { key: '$geoip_country_name', label: 'Country' },
    ],
    search: {
        label: 'More properties',
        load: searchProjectProperties,
        taxonomy: {
            kinds: PROPERTY_KINDS,
            variant: pickerVariant,
            values: loadPropertyValues,
            namespace: () => String(ApiConfig.getCurrentProjectId()),
        },
    },
    values: eventPropertyValues,
})

const BREAKDOWN_SEARCH: BreakdownSearch = {
    label: 'More properties',
    labelOf: ({ type, key }) => propertyLabel(key, type),
    load: async (search, signal) =>
        (await searchProjectProperties(search, signal)).map(({ key, label, source = 'event' }) => ({
            type: source,
            key,
            label,
        })),
    taxonomy: {
        kinds: BREAKDOWN_KINDS,
        variant: pickerVariant,
        values: loadPropertyValues,
        namespace: () => String(ApiConfig.getCurrentProjectId()),
    },
}

const BREAKDOWN_FILTER = defineFilter<BreakdownFilterConfig, BreakdownFilterValue>({
    ...breakdownFilterSpec([
        { type: 'event', key: '$browser', label: 'Browser' },
        { type: 'event', key: '$os', label: 'OS' },
        { type: 'event', key: '$device_type', label: 'Device type' },
        { type: 'event', key: '$geoip_country_name', label: 'Country' },
    ]),
    Control: (props: FilterControlProps<BreakdownFilterConfig, BreakdownFilterValue>) =>
        createElement(BreakdownFilter, { ...props, search: BREAKDOWN_SEARCH }),
})

/** A `query` variable's options: the first column of a HogQL query, in its order, without repeats. */
const hogqlVariableOptions: VariableOptionsLoader = async ({ query }, signal) => {
    if (!query) {
        return []
    }
    const node: HogQLQuery = { kind: NodeKind.HogQLQuery, query }
    const response = await performQuery(node, { signal, queryTelemetry: 'metadata' })
    return [...new Set((response.results ?? []).map((row: unknown[]) => String(row[0])))]
}

const COMPARE_FILTER = defineFilter<CompareFilterConfig, CompareTo>({ ...COMPARE_FILTER_SPEC, Control: CompareFilter })

const VARIABLE_FILTER = createVariableFilter({
    loadOptions: hogqlVariableOptions,
    queryHint: 'A HogQL query. Its first column holds the options.',
})

/** Keep the result stable between renders: each call makes a new time filter control. */
export function analyticsFilterKinds({ timezone }: { timezone?: string } = {}): FilterDefinition[] {
    return [createTimeFilter({ timezone }), PROPERTY_FILTER, BREAKDOWN_FILTER, COMPARE_FILTER, VARIABLE_FILTER]
}
