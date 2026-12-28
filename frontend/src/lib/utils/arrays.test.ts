import { chunk, groupBy, range } from 'lib/utils/arrays'

describe('arrays utils', () => {
    describe('groupBy', () => {
        it('groups items by string and numeric keys', () => {
            expect(
                groupBy(
                    [
                        { group: 'a', id: 1 },
                        { group: 'b', id: 2 },
                        { group: 'a', id: 3 },
                    ],
                    (item) => item.group
                )
            ).toEqual({
                a: [
                    { group: 'a', id: 1 },
                    { group: 'a', id: 3 },
                ],
                b: [{ group: 'b', id: 2 }],
            })

            expect(
                groupBy(
                    [
                        { group: 1, id: 1 },
                        { group: 2, id: 2 },
                        { group: 1, id: 3 },
                    ],
                    (item) => item.group
                )
            ).toEqual({
                1: [
                    { group: 1, id: 1 },
                    { group: 1, id: 3 },
                ],
                2: [{ group: 2, id: 2 }],
            })
        })

        it('handles Object.prototype property names and __proto__ without throwing or mutating prototype', () => {
            const items = [
                { key: 'constructor', id: 1 },
                { key: 'constructor', id: 2 },
                { key: 'toString', id: 3 },
                { key: 'hasOwnProperty', id: 4 },
                { key: 'hasOwnProperty', id: 5 },
                { key: '__proto__', id: 6 },
                { key: '__proto__', id: 7 },
            ]

            const grouped = groupBy(items, (item) => item.key)

            expect(grouped.constructor).toEqual([
                { key: 'constructor', id: 1 },
                { key: 'constructor', id: 2 },
            ])
            expect(grouped.toString).toEqual([{ key: 'toString', id: 3 }])
            expect(grouped.hasOwnProperty).toEqual([
                { key: 'hasOwnProperty', id: 4 },
                { key: 'hasOwnProperty', id: 5 },
            ])
            expect(Object.prototype.hasOwnProperty.call(grouped, '__proto__')).toBe(true)
            expect(grouped['__proto__']).toEqual([
                { key: '__proto__', id: 6 },
                { key: '__proto__', id: 7 },
            ])
            expect(Object.getPrototypeOf(grouped)).toBe(Object.prototype)
        })
    })

    describe('range', () => {
        it('creates simple range', () => {
            expect(range(4)).toEqual([0, 1, 2, 3])
        })

        it('creates offset range', () => {
            expect(range(1, 5)).toEqual([1, 2, 3, 4])
        })
    })

    describe('chunk', () => {
        it('splits into evenly-sized chunks', () => {
            expect(chunk([1, 2, 3, 4], 2)).toEqual([
                [1, 2],
                [3, 4],
            ])
        })

        it('leaves a smaller final chunk when not evenly divisible', () => {
            expect(chunk([1, 2, 3, 4, 5], 2)).toEqual([[1, 2], [3, 4], [5]])
        })

        it('returns one chunk when size exceeds length', () => {
            expect(chunk([1, 2], 10)).toEqual([[1, 2]])
        })

        it('returns an empty array for an empty input', () => {
            expect(chunk([], 3)).toEqual([])
        })
    })
})
