import {
    customPercentileName,
    isCustomPercentileMath,
    isTrimmedMeanMath,
    mathNameFromSettings,
    trimmedMeanName,
} from 'lib/utils/mathSettings'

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

describe('trimmed mean helpers', () => {
    test.each([
        [5, 95, 'trimmed mean (5th to 95th percentile)'],
        [10, 90, 'trimmed mean (10th to 90th percentile)'],
        [1, 99.5, 'trimmed mean (1st to 99.5th percentile)'],
        [undefined, 95, 'trimmed mean'],
        [5, null, 'trimmed mean'],
    ])('names the range %s to %s as %s', (lower, upper, expected) => {
        expect(trimmedMeanName(lower, upper)).toBe(expected)
    })

    test.each([
        [PropertyMathType.TrimmedMean, true],
        [CountPerActorMathType.TrimmedMean, true],
        [PropertyMathType.Average, false],
        [CountPerActorMathType.Average, false],
    ])('isTrimmedMeanMath(%s) is %s', (math, expected) => {
        expect(isTrimmedMeanMath(math)).toBe(expected)
    })
})

describe('mathNameFromSettings', () => {
    test.each([
        [{ math: PropertyMathType.CustomPercentile, math_percentile: 80 }, '80th percentile'],
        [
            {
                math: CountPerActorMathType.TrimmedMean,
                math_trim_lower_percentile: 10,
                math_trim_upper_percentile: 90,
            },
            'trimmed mean (10th to 90th percentile)',
        ],
        [{ math: PropertyMathType.P99, math_percentile: 80 }, null],
        [{ math: undefined }, null],
    ])('names %o as %s', (settings, expected) => {
        expect(mathNameFromSettings(settings)).toBe(expected)
    })
})
