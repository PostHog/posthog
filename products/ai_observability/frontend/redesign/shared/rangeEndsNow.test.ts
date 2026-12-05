import { rangeEndsNow } from './rangeEndsNow'

describe('rangeEndsNow', () => {
    it.each([
        ['a relative start with no end', { date_from: '-7d' }, true],
        ['a relative end', { date_from: '2026-09-01', date_to: '-1d' }, true],
        ['an absolute start with no end', { date_from: '2026-09-01' }, true],
        ['two absolute dates', { date_from: '2026-09-01', date_to: '2026-09-07' }, false],
    ])('is %s: %s', (_name, range, expected) => {
        expect(rangeEndsNow(range)).toBe(expected)
    })
})
