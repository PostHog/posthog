import { z } from 'zod'

import type { FilterSpec } from '../filters/filterSpec'
import { panelFilters, rejectedOverrideCount } from './panelFilters'

const kind = (type: string, configSchema: z.ZodType<unknown>): FilterSpec => ({
    type,
    addFilterOptions: [],
    configSchema,
    valueSchema: z.string(),
})
const KINDS = [kind('property', z.strictObject({ key: z.string() })), kind('breakdown', z.strictObject({}))]

const dashboardCountry = { id: 'country', type: 'property', config: { key: 'country' }, value: 'US' }
const dashboardBreakdown = { id: 'breakdown', type: 'breakdown', config: {}, value: 'browser' }
const ownService = { type: 'property', config: { key: 'service' }, value: 'checkout' }

describe('panelFilters', () => {
    it.each([
        ['stacks its own onto the dashboard filters', undefined, [], ['US', 'browser', 'checkout']],
        ['replaces the dashboard filters', true, [], ['checkout']],
        ['drops ignored kinds from both', undefined, ['breakdown'], ['US', 'checkout']],
    ])('%s', (_, replace, ignored, expected) => {
        const filters = panelFilters(
            [dashboardCountry, dashboardBreakdown],
            { replace, values: [ownService] },
            ignored,
            KINDS
        )
        expect(filters.map((filter) => filter.value)).toEqual(expected)
    })

    it("uses the panel's breakdown instead of the dashboard's and keeps the other dashboard filters", () => {
        const ownBreakdown = { type: 'breakdown', config: {}, value: 'os' }
        const filters = panelFilters([dashboardCountry, dashboardBreakdown], { values: [ownBreakdown] }, [], KINDS)
        expect(filters.map((filter) => filter.value)).toEqual(['US', 'os'])
    })

    it.each([
        ['an unknown kind or a value its kind rejects', KINDS, ['checkout'], 2],
        ['every override when the host has no filter kinds', undefined, [], 3],
    ])('drops %s', (_, kinds, expected, rejected) => {
        const own = {
            values: [
                ownService,
                { type: 'mystery', config: {}, value: 'x' },
                { type: 'property', config: { key: 'service' }, value: 42 },
            ],
        }
        expect(panelFilters([], own, [], kinds).map((filter) => filter.value)).toEqual(expected)
        expect(rejectedOverrideCount(own, kinds)).toBe(rejected)
    })
})
