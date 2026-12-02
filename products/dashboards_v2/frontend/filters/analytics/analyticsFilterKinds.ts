import { ApiConfig } from 'lib/api'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { eventsValuesRetrieve, propertyDefinitionsList } from '~/generated/core/api'
import { PropertyDefinitionsListType } from '~/generated/core/api.schemas'
import { performQuery } from '~/queries/query'
import { type HogQLQuery, NodeKind } from '~/queries/schema/schema-general'
import { getCoreFilterDefinition } from '~/taxonomy/helpers'

import { BreakdownFilter } from '../breakdown/BreakdownFilter'
import {
    type BreakdownFilterConfig,
    type BreakdownFilterValue,
    breakdownFilterSpec,
} from '../breakdown/breakdownFilterSpec'
import { type FilterDefinition, defineFilter } from '../filterDefinition'
import { createPropertyFilter } from '../property/createPropertyFilter'
import type { FeaturedProperty, PropertyValues } from '../property/propertyFilterSpec'
import { createTimeFilter } from '../time/createTimeFilter'
import { createVariableFilter } from '../variable/createVariableFilter'
import type { VariableOptionsLoader } from '../variable/VariableFilter'

/**
 * Recent values of an event property, most common first. Person properties get no suggestions, so they are typed. The
 * API can answer from a stale cache while it refreshes in the background, which `refreshing` passes on.
 */
const eventPropertyValues: PropertyValues = async ({ key, source }, search, signal) => {
    if (source !== 'event') {
        return []
    }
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

const LIMIT = 30

/** The project's event and person properties whose name matches, preserving distinct event and person keys. */
async function searchProjectProperties(search: string, signal: AbortSignal): Promise<FeaturedProperty[]> {
    const projectId = String(ApiConfig.getCurrentProjectId())
    const [events, persons] = await Promise.all(
        [PropertyDefinitionsListType.Event, PropertyDefinitionsListType.Person].map((type) =>
            propertyDefinitionsList(projectId, { type, search, limit: LIMIT, exclude_hidden: true }, { signal })
        )
    )
    const seen = new Set<string>()
    const pick = (
        names: string[],
        source: FeaturedProperty['source'],
        group: TaxonomicFilterGroupType
    ): FeaturedProperty[] =>
        names.flatMap((key) => {
            const id = `${source}:${key}`
            if (seen.has(id)) {
                return []
            }
            seen.add(id)
            return [{ key, source, label: getCoreFilterDefinition(key, group)?.label ?? key }]
        })
    return [
        ...pick(
            events.results.map((property) => property.name),
            'event',
            TaxonomicFilterGroupType.EventProperties
        ),
        ...pick(
            persons.results.map((property) => property.name),
            'person',
            TaxonomicFilterGroupType.PersonProperties
        ),
    ]
}

const PROPERTY_FILTER = createPropertyFilter({
    featured: [
        { key: '$browser', label: 'Browser' },
        { key: '$os', label: 'OS' },
        { key: '$device_type', label: 'Device type' },
        { key: '$geoip_country_name', label: 'Country' },
    ],
    search: { label: 'More properties', load: searchProjectProperties },
    values: eventPropertyValues,
})

const BREAKDOWN_FILTER = defineFilter<BreakdownFilterConfig, BreakdownFilterValue>({
    ...breakdownFilterSpec([
        { type: 'event', key: '$browser', label: 'Browser' },
        { type: 'event', key: '$os', label: 'OS' },
        { type: 'event', key: '$device_type', label: 'Device type' },
        { type: 'event', key: '$geoip_country_name', label: 'Country' },
    ]),
    Control: BreakdownFilter,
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

const VARIABLE_FILTER = createVariableFilter({
    loadOptions: hogqlVariableOptions,
    queryHint: 'A HogQL query. Its first column holds the options.',
})

/** Keep the result stable between renders: each call makes a new time filter control. */
export function analyticsFilterKinds({ timezone }: { timezone?: string } = {}): FilterDefinition[] {
    return [createTimeFilter({ timezone }), PROPERTY_FILTER, BREAKDOWN_FILTER, VARIABLE_FILTER]
}
