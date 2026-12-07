import { replayLayoutFrom, staffReplayLayout } from './replayLayout'

describe('replayLayoutFrom', () => {
    it.each([
        [false, null, 'compact'],
        [true, null, 'classic'],
        [true, 'compact', 'compact'],
        [false, 'youtube', 'youtube'],
        [false, 'classic', 'classic'],
    ])('preferClassic %p, staff override %p gives %s', (preferClassic, override, expected) => {
        expect(replayLayoutFrom(preferClassic, override as any)).toBe(expected)
    })
})

describe('staffReplayLayout', () => {
    it.each([
        [null, 'compact'],
        ['landing', 'compact'],
        ['youtube', 'youtube'],
        ['classic', 'classic'],
        ['compact', 'compact'],
    ])('stored override %p gives %s', (stored, expected) => {
        expect(staffReplayLayout(stored as any)).toBe(expected)
    })
})
