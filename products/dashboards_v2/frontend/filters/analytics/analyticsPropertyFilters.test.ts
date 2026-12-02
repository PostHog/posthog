import { PropertyFilterType, PropertyOperator } from '~/types'

import type { AppliedFilter } from '../filtersContext'
import type { PropertyFilterConfig } from '../property/propertyFilterSpec'
import { analyticsPropertyFilters } from './analyticsPropertyFilters'

const applied = (config: PropertyFilterConfig, operator: PropertyOperator, value?: string[]): AppliedFilter => ({
    id: 'a',
    type: 'property',
    config,
    value: [{ operator, ...(value ? { value } : {}) }],
})

describe('analyticsPropertyFilters', () => {
    it.each([
        [
            'session',
            applied({ key: '$channel_type', source: 'session' }, PropertyOperator.Exact, ['Direct']),
            {
                type: PropertyFilterType.Session,
                key: '$channel_type',
                operator: PropertyOperator.Exact,
                value: ['Direct'],
            },
        ],
        [
            'group',
            applied({ key: 'plan', source: 'group', groupTypeIndex: 1 }, PropertyOperator.Exact, ['pro']),
            {
                type: PropertyFilterType.Group,
                key: 'plan',
                group_type_index: 1,
                operator: PropertyOperator.Exact,
                value: ['pro'],
            },
        ],
        [
            'cohort',
            applied({ key: '42', source: 'cohort' }, PropertyOperator.NotIn),
            { type: PropertyFilterType.Cohort, key: 'id', operator: PropertyOperator.NotIn, value: 42 },
        ],
    ])('reads a %s filter as its own kind of property filter', (_source, filter, expected) => {
        expect(analyticsPropertyFilters([filter])).toEqual([expected])
    })
})
