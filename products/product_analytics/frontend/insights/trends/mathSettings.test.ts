import { customPercentileName, isCustomPercentileMath } from 'lib/utils/mathSettings'

import { CountPerActorMathType, PropertyMathType } from '~/types'

describe('custom percentile helpers', () => {
    test.each([
        [80, '80th percentile'],
        [21, '21st percentile'],
        [92, '92nd percentile'],
        [33, '33rd percentile'],
        [11, '11th percentile'],
        [99.9, '99.9th percentile'],
        [0, '0th percentile'],
        [undefined, 'custom percentile'],
        [null, 'custom percentile'],
    ])('names percentile %s as %s', (percentile, expected) => {
        expect(customPercentileName(percentile)).toBe(expected)
    })

    test.each([
        [PropertyMathType.CustomPercentile, true],
        [CountPerActorMathType.CustomPercentile, true],
        [PropertyMathType.P99, false],
        [CountPerActorMathType.Median, false],
        [undefined, false],
    ])('isCustomPercentileMath(%s) is %s', (math, expected) => {
        expect(isCustomPercentileMath(math)).toBe(expected)
    })
})
