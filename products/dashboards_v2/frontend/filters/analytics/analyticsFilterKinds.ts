import { ApiConfig } from 'lib/api'

import { eventsValuesRetrieve } from '~/generated/core/api'
import { performQuery } from '~/queries/query'
import { type HogQLQuery, NodeKind } from '~/queries/schema/schema-general'

import { BreakdownFilter } from '../breakdown/BreakdownFilter'
import {
    type BreakdownFilterConfig,
    type BreakdownFilterValue,
    breakdownFilterSpec,
} from '../breakdown/breakdownFilterSpec'
import { type FilterDefinition, defineFilter } from '../filterDefinition'
import { createPropertyFilter } from '../property/createPropertyFilter'
import type { PropertyValues } from '../property/propertyFilterSpec'
import { createTimeFilter } from '../time/createTimeFilter'
import { createVariableFilter } from '../variable/createVariableFilter'
import type { VariableOptionsLoader } from '../variable/VariableFilter'
import { searchAnalyticsProperties } from './searchAnalyticsProperties'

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

const PROPERTY_FILTER = createPropertyFilter({
    featured: [
        { key: '$browser', label: 'Browser' },
        { key: '$os', label: 'OS' },
        { key: '$device_type', label: 'Device type' },
        { key: '$geoip_country_name', label: 'Country' },
    ],
    search: { label: 'More properties', load: searchAnalyticsProperties },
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
