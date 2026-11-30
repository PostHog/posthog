import { z } from 'zod'

import type { FilterSpec } from '../../filters/filterSpec'
import { chartFilters, rejectedOverrideCount } from './chartSpec'

const dashboardCountry = { id: 'country', type: 'property', config: { key: 'country' }, value: 'US' }
const dashboardBreakdown = { id: 'breakdown', type: 'breakdown', config: {}, value: 'browser' }
const ownService = { type: 'property', config: { key: 'service' }, value: 'checkout' }

describe('chartFilters', () => {
    it.each([
        ['stacks its own onto the dashboard filters', undefined, [], ['US', 'browser', 'checkout']],
        ['replaces the dashboard filters', true, [], ['checkout']],
        ['drops ignored kinds from both', undefined, ['breakdown'], ['US', 'checkout']],
    ])('%s', (_, replace, ignored, expected) => {
        const filters = chartFilters([dashboardCountry, dashboardBreakdown], { replace, values: [ownService] }, ignored)
        expect(filters.map((filter) => filter.value)).toEqual(expected)
    })

    it("uses the chart's breakdown instead of the dashboard's and keeps the other dashboard filters", () => {
        const ownBreakdown = { type: 'breakdown', config: {}, value: 'os' }
        const filters = chartFilters([dashboardCountry, dashboardBreakdown], { values: [ownBreakdown] }, [])
        expect(filters.map((filter) => filter.value)).toEqual(['US', 'os'])
    })

    it('drops an override that no known filter kind accepts', () => {
        const property: FilterSpec = {
            type: 'property',
            addFilterOptions: [],
            configSchema: z.strictObject({ key: z.string() }),
            valueSchema: z.string(),
        }
        const unknownKind = { type: 'mystery', config: {}, value: 'x' }
        const badValue = { type: 'property', config: { key: 'service' }, value: 42 }
        const filters = chartFilters([], { values: [ownService, unknownKind, badValue] }, [], [property])
        expect(filters.map((filter) => filter.value)).toEqual(['checkout'])
        expect(rejectedOverrideCount({ values: [ownService, unknownKind, badValue] }, [property])).toBe(2)
    })
})
