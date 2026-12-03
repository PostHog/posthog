import { createBreakdownFilter } from '../breakdown/createBreakdownFilter'
import type { FilterDefinition } from '../filterDefinition'
import { createPropertyFilter } from '../property/createPropertyFilter'
import { createTimeFilter } from '../time/createTimeFilter'
import { eventPropertyValues } from './eventPropertyValues'
import { searchProjectProperties } from './searchProjectProperties'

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

const BREAKDOWN_FILTER = createBreakdownFilter([
    { type: 'event', key: '$browser', label: 'Browser' },
    { type: 'event', key: '$os', label: 'OS' },
    { type: 'event', key: '$device_type', label: 'Device type' },
    { type: 'event', key: '$geoip_country_name', label: 'Country' },
])

/** Keep the result stable between renders: each call makes a new time filter control. */
export function analyticsFilterKinds({ timezone }: { timezone?: string } = {}): FilterDefinition[] {
    return [createTimeFilter({ timezone }), PROPERTY_FILTER, BREAKDOWN_FILTER]
}
