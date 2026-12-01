import { durationSeconds, parseDuration } from './duration'

describe('duration', () => {
    it.each([
        ['7d', { amount: 7, unit: 'd', negative: false }],
        ['1.5h', { amount: 1.5, unit: 'h', negative: false }],
        ['.5m', { amount: 0.5, unit: 'm', negative: false }],
        ['45s', { amount: 45, unit: 's', negative: false }],
        ['0d', { amount: 0, unit: 'd', negative: false }],
        ['-45d', { amount: 45, unit: 'd', negative: true }],
    ])('parses %p', (value, expected) => {
        expect(parseDuration(value)).toEqual(expected)
    })

    it.each([
        [''],
        ['5'],
        ['d'],
        ['5D'],
        ['5 d'],
        [' 5d'],
        ['5d '],
        ['5days'],
        ['1.2.3d'],
        ['1e3d'],
        ['--5d'],
        ['+5d'],
        ['1,5d'],
        ['5w'],
        ['٥d'],
    ])('rejects %p', (value) => {
        expect(parseDuration(value)).toBeNull()
    })

    it.each([
        ['7d', 604800],
        ['12h', 43200],
        ['90m', 5400],
        ['45s', 45],
    ])('converts %p to seconds', (value, expected) => {
        expect(durationSeconds(value)).toBe(expected)
    })

    it('refuses a signed duration', () => {
        expect(durationSeconds('-7d')).toBeNull()
        expect(parseDuration('-7d')).toEqual({ amount: 7, unit: 'd', negative: true })
    })

    it('applies no ceiling of its own', () => {
        expect(durationSeconds('365d')).toBe(365 * 86400)
    })
})
