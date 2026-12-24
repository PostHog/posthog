import { buildIntegerMatcherWithPercentage, buildStrictIntegerMatcher } from './matchers'

describe('buildIntegerMatcherWithPercentage', () => {
    it.each([
        ['', 123, false],
        [undefined, 123, false],
        ['*', 123, true],
        ['*', 456, true],
        ['123,456', 123, true],
        ['123,456', 456, true],
        ['123,456', 789, false],
        ['*:1.0', 123, true],
        ['*:0', 123, false],
        ['123,*:0', 123, true],
        ['123,*:0', 456, false],
    ])('buildIntegerMatcherWithPercentage(%s)(%s) === %s', (config, id, expected) => {
        expect(buildIntegerMatcherWithPercentage(config as string | undefined)(id as number)).toBe(expected)
    })
})

describe('buildStrictIntegerMatcher', () => {
    it.each([
        ['', 123, false],
        [undefined, 123, false],
        ['*', 123, true],
        [' * ', 123, true],
        ['123', 123, true],
        [' 123 , 456 ', 456, true],
        ['123,456', 789, false],
        ['123oops', 123, false],
        ['12x,456', 12, false],
        ['12x,456', 456, true],
        ['1e2', 100, false],
        ['-1', 1, false],
        ['123,*', 456, false],
        ['*,', 456, false],
        [',*', 456, false],
    ])('buildStrictIntegerMatcher(%s)(%s) === %s', (config, id, expected) => {
        expect(buildStrictIntegerMatcher(config as string | undefined, true)(id as number)).toBe(expected)
    })
})
