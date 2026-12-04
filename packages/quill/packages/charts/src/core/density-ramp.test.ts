import { normalizeDensity, resolveDensityScale } from './density-ramp'

describe('density-ramp', () => {
    it.each([
        ['zero value maps to 0', 0, 100, 'log', 0],
        ['zero max maps to 0', 5, 0, 'log', 0],
        ['max value maps to 1', 100, 100, 'log', 1],
        ['linear is proportional', 50, 100, 'linear', 0.5],
    ] as const)('normalizeDensity: %s', (_name, value, max, scale, expected) => {
        expect(normalizeDensity(value, max, scale)).toBeCloseTo(expected)
    })

    it.each([
        ['auto picks log for long-tailed values', [1, 2, 1, 500, 3, 1, 2, 800], 'auto', 'log'],
        ['auto picks linear for even values', [76, 169, 335, 150, 200, 120], 'auto', 'linear'],
        ['an explicit scale wins over the data', [1, 2, 1, 500, 3, 1, 2, 800], 'linear', 'linear'],
    ] as const)('resolveDensityScale: %s', (_name, values, scale, expected) => {
        expect(resolveDensityScale(values, scale)).toBe(expected)
    })

    it('log normalization lifts small counts above linear so the long tail stays visible', () => {
        expect(normalizeDensity(2, 1000, 'log')).toBeGreaterThan(normalizeDensity(2, 1000, 'linear'))
    })
})
