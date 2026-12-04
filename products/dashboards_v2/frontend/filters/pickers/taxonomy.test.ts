import { type TaxonomyItem, countUnitFor, formatCount, formatShare, rankKind } from './taxonomy'

const item = (key: string, extra: Partial<TaxonomyItem> = {}): TaxonomyItem => ({ key, label: key, ...extra })

describe('rankKind', () => {
    const suggested = [
        item('$browser', { share: 0.9 }),
        item('plan', { share: 0.4 }),
        item('$os', { share: 0.95 }),
        item('$feature/new-checkout', { share: 0.5 }),
        item('invoice_id'),
    ]

    it('puts recent picks first, then seen properties busiest first, then the rest, with flags apart', () => {
        const ranked = rankKind(suggested, [], '', ['plan'])
        expect(ranked.recent.map((i) => i.key)).toEqual(['plan'])
        expect(ranked.seen.map((i) => i.key)).toEqual(['$os', '$browser'])
        expect(ranked.other.map((i) => i.key)).toEqual(['invoice_id'])
        expect(ranked.flags.map((i) => i.key)).toEqual(['$feature/new-checkout'])
        expect(ranked.total).toBe(5)
    })

    it('keeps the share a suggestion had when the server search finds it again, and adds new matches', () => {
        const ranked = rankKind(
            suggested,
            [item('$browser', { type: 'String' }), item('browser_language')],
            'brows',
            []
        )
        expect(ranked.seen).toEqual([item('$browser', { share: 0.9, type: 'String' })])
        expect(ranked.other.map((i) => i.key)).toEqual(['browser_language'])
    })

    it('gives a listed property the share the sample saw, as one row with the type the list knows', () => {
        const ranked = rankKind([item('$browser', { type: 'String' }), item('invoice_id')], [], '', [], '', [
            item('$browser', { share: 0.9 }),
            item('$os', { share: 0.95 }),
        ])
        expect(ranked.seen).toEqual([item('$os', { share: 0.95 }), item('$browser', { share: 0.9, type: 'String' })])
        expect(ranked.other.map((i) => i.key)).toEqual(['invoice_id'])
        expect(ranked.total).toBe(3)
    })

    it.each([
        { name: 'keeps a loose server match for the current text', searchedFor: 'payng', kept: ['Paying customers'] },
        { name: 'drops a stale answer that no longer matches', searchedFor: 'pay', kept: [] },
    ])('$name', ({ searchedFor, kept }) => {
        const ranked = rankKind([], [item('12', { label: 'Paying customers' })], 'payng', [], searchedFor)
        expect(ranked.other.map((i) => i.label)).toEqual(kept)
    })

    it('lists matching flags with everything else while searching', () => {
        const ranked = rankKind(suggested, [], 'checkout', [])
        expect(ranked.seen.map((i) => i.key)).toEqual(['$feature/new-checkout'])
        expect(ranked.flags).toEqual([])
    })
})

describe('formatShare', () => {
    test.each([
        [0.004, '<1%'],
        [0, '0%'],
        [0.426, '43%'],
        [1, '100%'],
    ])('%s reads %s', (share, text) => expect(formatShare(share)).toBe(text))
})

describe('formatCount', () => {
    test.each([
        [950, '950'],
        [1000, '1k'],
        [1240, '1.2k'],
        [34_000, '34k'],
        [1_200_000, '1.2M'],
    ])('%s reads %s', (count, text) => expect(formatCount(count)).toBe(text))
})

describe('countUnitFor', () => {
    const people = { one: 'person', other: 'people' }

    it.each([
        [0, 'people'],
        [1, 'person'],
        [2, 'people'],
    ])('%s reads %s', (count, unit) => expect(countUnitFor(people, count)).toBe(unit))
})
