import { nestsDeeperThan } from './json-depth'

describe('nestsDeeperThan', () => {
    const arrays = (levels: number): unknown => {
        let value: unknown = 1
        for (let i = 0; i < levels; i++) {
            value = [value]
        }
        return value
    }
    const objects = (levels: number): unknown => {
        let value: unknown = 1
        for (let i = 0; i < levels; i++) {
            value = { k: value }
        }
        return value
    }

    it.each([
        ['a string', 'deep', false],
        ['null', null, false],
        ['arrays at the limit', arrays(3), false],
        ['arrays past the limit', arrays(4), true],
        ['objects at the limit', objects(3), false],
        ['objects past the limit', objects(4), true],
        ['an empty container past the limit', [[[[]]]], true],
        ['arrays and objects mixed past the limit', { a: [{ b: [1] }] }, true],
        ['a deep branch behind shallow siblings', { a: 1, b: [1, 2], c: { d: 'x' }, e: { f: { g: { h: 1 } } } }, true],
        ['a deep branch inside a wide array', [1, 2, 3, [4, [5, [6]]]], true],
        ['many shallow siblings', Object.fromEntries(Array.from({ length: 1000 }, (_, i) => [`k${i}`, [i]])), false],
    ])('with a limit of 3, %s returns %s', (_label, value, expected) => {
        expect(nestsDeeperThan(value, 3)).toBe(expected)
    })

    it('answers without walking a branch nested deep enough to overflow the stack', () => {
        expect(nestsDeeperThan(arrays(1_000_000), 512)).toBe(true)
    })
})
