import { FilterLogicalOperator, UniversalFiltersGroup } from '~/types'

import { pruneEmptyGroups } from './HogFunctionLogFilters'

const leaf = { key: 'service.name', operator: 'exact', value: 'api', type: 'log_attribute' }
const group = (type: FilterLogicalOperator, values: unknown[]): UniversalFiltersGroup =>
    ({ type, values }) as UniversalFiltersGroup

describe('pruneEmptyGroups', () => {
    test.each([
        [
            'drops an emptied sibling group',
            group(FilterLogicalOperator.Or, [
                group(FilterLogicalOperator.And, [leaf]),
                group(FilterLogicalOperator.And, []),
            ]),
            group(FilterLogicalOperator.Or, [group(FilterLogicalOperator.And, [leaf])]),
        ],
        [
            'collapses a tree with no leaves to an empty root',
            group(FilterLogicalOperator.And, [group(FilterLogicalOperator.Or, [group(FilterLogicalOperator.And, [])])]),
            group(FilterLogicalOperator.And, []),
        ],
    ])('%s', (_, input, expected) => {
        expect(pruneEmptyGroups(input)).toEqual(expected)
    })
})
