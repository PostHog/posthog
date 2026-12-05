import { toHogDate, toHogDateTime } from '../stl/date'
import {
    calculateCost,
    convertHogToJS,
    convertJSToHog,
    CostCache,
    getNestedValue,
    unifyComparisonTypes,
} from '../utils'

const PTR_COST = 8

describe('hogvm utils', () => {
    describe('unifyComparisonTypes temporal ordering', () => {
        // Regression: `is date after`/`is date before` filters compile to `toDateTime(x) > toDateTime(y)`,
        // and the VM's GT opcode does `unifyComparisonTypes(a, b)` then `a > b`. Two HogDateTime objects
        // fell through unchanged, so `object > object` coerced to "[object Object]" and was always false —
        // realtime workflow date filters never matched. They must order by epoch seconds.
        // These must be the exact instants the labels claim: the equality cases below compare them
        // against the ISO strings, so an approximate value would silently pass the ordering cases
        // (which only need later > earlier) while making the equality cases unprovable.
        const laterDateTime = toHogDateTime(1782604800) // 2026-06-28 00:00:00 UTC
        const earlierDateTime = toHogDateTime(1782172800) // 2026-06-23 00:00:00 UTC
        const laterDate = toHogDate(2026, 6, 28) // UTC midnight, exercises the isHogDate branch
        const earlierDate = toHogDate(2026, 6, 23)

        // Cover both temporalSeconds branches (HogDateTime → .dt, HogDate → toHogDateTime().dt) and the
        // cross-type pairings — the GT opcode does `unifyComparisonTypes(a, b)` then `a > b`.
        test.each([
            ['HogDateTime vs HogDateTime', laterDateTime, earlierDateTime],
            ['HogDate vs HogDate', laterDate, earlierDate],
            ['HogDate vs HogDateTime', laterDate, earlierDateTime],
            ['HogDateTime vs HogDate', laterDateTime, earlierDate],
        ])('orders %s chronologically', (_label, later, earlier) => {
            const [a, b] = unifyComparisonTypes(later, earlier)
            expect(a > b).toBe(true)
            expect(a < b).toBe(false)
        })

        test('equal instants compare equal', () => {
            const [a, b] = unifyComparisonTypes(laterDateTime, toHogDateTime(1782604800))
            expect(a === b).toBe(true)
        })

        // Regression: a hand-written SQL trigger filter like `timestamp > toDateTime('2026-06-01')`
        // only wraps the RHS in toDateTime, so the VM ends up unifying a plain ISO string against a
        // HogDateTime object. Before this fix temporalSeconds(string) was null, the pair fell through
        // unchanged, and `string > object` was always false — the trigger silently never fired.
        const laterIsoTimestamp = '2026-06-28T00:00:00.000Z' // same instant as laterDateTime
        const earlierIsoTimestamp = '2026-06-23T00:00:00.000Z' // same instant as earlierDateTime

        test.each([
            ['string vs HogDateTime', laterIsoTimestamp, earlierDateTime],
            ['HogDateTime vs string', laterDateTime, earlierIsoTimestamp],
        ])('orders %s chronologically by parsing the string as a date', (_label, later, earlier) => {
            const [a, b] = unifyComparisonTypes(later, earlier)
            expect(a > b).toBe(true)
            expect(a < b).toBe(false)
        })

        test('a non-date string against a temporal value falls through unchanged', () => {
            const [a, b] = unifyComparisonTypes('not-a-date', laterDateTime)
            expect(a).toBe('not-a-date')
            expect(b).toBe(laterDateTime)
        })

        // The EQ/NOT_EQ opcodes call unifyComparisonTypes too, so a bare-field `timestamp ==
        // toDateTime('…')` coerces just like the ordering ops. Pinned here because the Rust VM had to
        // be taught the same thing separately (its `eq_op` only handled the both-temporal case, so it
        // answered false where this answers true) — all six opcodes must agree across the three VMs.
        test.each([
            ['string vs HogDateTime', laterIsoTimestamp, laterDateTime],
            ['HogDateTime vs string', laterDateTime, laterIsoTimestamp],
        ])('compares %s equal when they are the same instant', (_label, left, right) => {
            const [a, b] = unifyComparisonTypes(left, right)
            expect(a === b).toBe(true)
        })

        test('a string and a temporal at different instants are not equal', () => {
            const [a, b] = unifyComparisonTypes(earlierIsoTimestamp, laterDateTime)
            expect(a === b).toBe(false)
        })
    })

    test('calculateCost', async () => {
        expect(calculateCost(1)).toBe(PTR_COST)
        expect(calculateCost('hello')).toBe(PTR_COST + 5)
        expect(calculateCost(true)).toBe(PTR_COST)
        expect(calculateCost(null)).toBe(PTR_COST)
        expect(calculateCost([])).toBe(PTR_COST)
        expect(calculateCost([1])).toBe(PTR_COST * 2)
        expect(calculateCost(['hello'])).toBe(PTR_COST * 2 + 5)
        expect(calculateCost({})).toBe(PTR_COST)
        expect(calculateCost({ key: 'value' })).toBe(PTR_COST * 3 + 3 + 5)
        expect(calculateCost(new Map([['key', 'value']]))).toBe(PTR_COST * 3 + 3 + 5)
        expect(
            calculateCost(
                new Map<any, any>([
                    ['key', 'value'],
                    ['key2', new Map<any, any>([['key', 'value']])],
                ])
            )
        ).toBe(PTR_COST * 7 + 3 + 5 + 4 + 3 + 5)
    })

    test('calculateCost with cycles', async () => {
        const obj: Record<string, any> = {}
        obj['key'] = obj
        expect(calculateCost(obj)).toBe(PTR_COST * 3 + 3)
    })

    describe('CostCache', () => {
        const leaf = new Map<any, any>([['name', 'leaf']])
        const selfLoop: Record<string, any> = { pad: 'padding' }
        selfLoop.self = selfLoop
        const first = new Map<any, any>([['name', 'first']])
        const second = new Map<any, any>([['first', first]])
        first.set('second', second)
        const sparse: any[] = [leaf, 'text']
        sparse[5] = undefined
        sparse[9] = 1

        test.each([
            ['a value held in several places', [[leaf, leaf, { again: leaf }], leaf]],
            ['an object used as a map key', [new Map<any, any>([[leaf, [leaf]]]), leaf]],
            ['a sparse array', [sparse, leaf]],
            ['a loop reached from outside it', [[selfLoop, { inner: selfLoop }], selfLoop]],
            ['a loop of two values, each asked for', [[first, second], second, first]],
        ])('agrees with calculateCost for %s, in any order and on repeat', (_label, values) => {
            for (const order of [values, [...values].reverse()]) {
                const cache = new CostCache()
                for (const value of [...order, ...order]) {
                    expect(cache.costOf(value)).toBe(calculateCost(value))
                }
            }
        })

        test('gives the new cost of a holder after clear, when a value inside it has changed', () => {
            const inner = new Map<any, any>([['k', 'v']])
            const holder = [inner, [inner]]
            const cache = new CostCache()
            cache.costOf(holder)
            inner.set('k', 'a much longer value')
            cache.clear()
            expect(cache.costOf(holder)).toBe(calculateCost(holder))
        })
    })

    test('convertJSToHog preserves circular references', () => {
        const obj: any = { a: null, b: true }
        obj.a = obj
        const hog = convertJSToHog(obj)
        expect(hog.get('a') === hog).toBe(true)
    })

    test('convertHogToJs preserves circular references', () => {
        const obj: any = { a: null, b: true }
        obj.a = obj
        const js = convertHogToJS(obj)
        expect(js.a === js).toBe(true)

        const map: any = new Map([
            ['a', null],
            ['b', true],
        ])
        map.set('a', map)
        const js2 = convertHogToJS(map)
        expect(js2.a === js2).toBe(true)
    })

    describe('getNestedValue', () => {
        test.each([
            ['own string key on plain object', { a: 1 }, ['a'], 1],
            ['missing key on plain object', { a: 1 }, ['b'], null],
            ['nested own keys on plain object', { a: { b: 2 } }, ['a', 'b'], 2],
            ['inherited toString returns null', {}, ['toString'], null],
            ['inherited hasOwnProperty returns null', {}, ['hasOwnProperty'], null],
            ['inherited constructor returns null', {}, ['constructor'], null],
            ['__proto__ does not traverse the chain', {}, ['__proto__'], null],
            ['Map key lookup', new Map([['a', 1]]), ['a'], 1],
            ['array index 1 returns first element', ['x', 'y'], [1], 'x'],
            ['array index -1 returns last element', ['x', 'y'], [-1], 'y'],
        ])('%s', (_label, obj, chain, expected) => {
            expect(getNestedValue(obj, chain)).toEqual(expected)
        })

        test('throws on zero-index array access', () => {
            expect(() => getNestedValue([1, 2], [0])).toThrow('Hog arrays start from index 1')
        })

        test('does not return inherited values from an array prototype', () => {
            expect(getNestedValue([], ['push'])).toBeNull()
            expect(getNestedValue([], ['map'])).toBeNull()
        })
    })
})
