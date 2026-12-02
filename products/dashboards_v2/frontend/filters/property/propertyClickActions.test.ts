import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import type { FiltersController } from '../useFiltersController'
import { propertyClickAction } from './propertyClickActions'
import { PROPERTY_FILTER_TYPE } from './propertyFilterSpec'

const labels = { breakdown: '$browser', breakdown_value: 'Chrome' }

describe('propertyClickAction', () => {
    it.each([
        { locked: false, canChangeLocked: false, expected: null },
        { locked: true, canChangeLocked: true, expected: null },
        { locked: true, canChangeLocked: false, expected: 'An editor locked this filter' },
    ])('locked=$locked canChangeLocked=$canChangeLocked', ({ locked, canChangeLocked, expected }) => {
        const saved = [
            { id: 'f', type: PROPERTY_FILTER_TYPE, config: { key: '$browser' }, locked, value: [] },
        ] as unknown as SavedFilter[]
        const filters = { kinds: [], values: {}, onValueChange: jest.fn() } as unknown as FiltersController
        expect(propertyClickAction('filter-to', labels, { filters, saved, canChangeLocked })?.disabledReason).toBe(
            expected
        )
    })
})
