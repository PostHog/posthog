import { mixColors, pickShadeScale, prefersLightText, resolveCssColor, shadeLevel } from './color-utils'
import { DEFAULT_CHART_COLORS } from './theme'

describe('mixColors', () => {
    it.each([
        {
            name: 'midpoint is halfway between the two colors',
            from: '#000000',
            to: '#ffffff',
            t: 0.5,
            expected: 'rgb(128, 128, 128)',
        },
        { name: 't=0 returns the from color', from: '#000000', to: '#ffffff', t: 0, expected: 'rgb(0, 0, 0)' },
        { name: 't=1 returns the to color', from: '#000000', to: '#ffffff', t: 1, expected: 'rgb(255, 255, 255)' },
        { name: 't below 0 clamps to the from color', from: '#000000', to: '#ffffff', t: -1, expected: 'rgb(0, 0, 0)' },
        {
            name: 't above 1 clamps to the to color',
            from: '#000000',
            to: '#ffffff',
            t: 2,
            expected: 'rgb(255, 255, 255)',
        },
        {
            name: 'interpolates opacity',
            from: 'rgba(255, 0, 0, 0.2)',
            to: 'rgba(255, 0, 0, 0.8)',
            t: 0.5,
            expected: 'rgba(255, 0, 0, 0.5)',
        },
    ])('$name', ({ from, to, t, expected }) => {
        expect(mixColors(from, to, t)).toBe(expected)
    })

    it('returns the original string when a color cannot be parsed', () => {
        expect(mixColors('not-a-color', '#ffffff', 0.5)).toBe('not-a-color')
    })
})

describe('resolveCssColor', () => {
    // Canvas can't resolve `var()`; if this stops resolving a variable accent, the Heatmap ramp
    // (dimColor → d3 parse → fillStyle) gets an unparseable string and cells render blank.
    function rootWithVars(vars: Record<string, string>): HTMLElement {
        const el = document.createElement('div')
        for (const [name, value] of Object.entries(vars)) {
            el.style.setProperty(name, value)
        }
        document.body.appendChild(el)
        return el
    }

    afterEach(() => {
        document.body.replaceChildren()
    })

    it('passes a concrete color through unchanged', () => {
        expect(resolveCssColor('#1d4aff')).toBe('#1d4aff')
        expect(resolveCssColor('rgb(1, 2, 3)')).toBe('rgb(1, 2, 3)')
    })

    it('resolves a CSS variable to its computed value', () => {
        const root = rootWithVars({ '--data-color-1': '#abcdef' })
        expect(resolveCssColor('var(--data-color-1)', { root })).toBe('#abcdef')
    })

    it('uses the fallback when the variable is undefined', () => {
        const root = rootWithVars({})
        expect(resolveCssColor('var(--missing, #123456)', { root })).toBe('#123456')
    })

    it.each([
        ['the given fallback', { fallback: '#654321' }, '#654321'],
        ['the first palette color', {}, DEFAULT_CHART_COLORS[0]],
    ])('returns %s, never the raw var(), when the variable is undefined', (_, options, expected) => {
        const root = rootWithVars({})
        expect(resolveCssColor('var(--missing)', { root, ...options })).toBe(expected)
    })
})

// A luminance cutoff or WCAG 2 picks black on the mid tones here, where white reads better.
describe('prefersLightText', () => {
    it.each([
        { color: '#f14f58', expected: true },
        { color: '#a56eff', expected: true },
        { color: '#1d4aff', expected: true },
        { color: '#e4a604', expected: false },
        { color: '#41cbc4', expected: false },
        { color: 'not-a-color', expected: false },
    ])('$color -> $expected', ({ color, expected }) => {
        expect(prefersLightText(color)).toBe(expected)
    })
})

describe('shades', () => {
    it.each([
        ['zero value maps to 0', 0, 100, 'log', 0],
        ['zero max maps to 0', 5, 0, 'log', 0],
        ['max value maps to 1', 100, 100, 'log', 1],
        ['linear is proportional', 50, 100, 'linear', 0.5],
    ] as const)('shadeLevel: %s', (_name, value, max, scale, expected) => {
        expect(shadeLevel(value, max, scale)).toBeCloseTo(expected)
    })

    it.each([
        ['auto picks log for long-tailed values', [1, 2, 1, 500, 3, 1, 2, 800], 'auto', 'log'],
        ['auto picks linear for even values', [76, 169, 335, 150, 200, 120], 'auto', 'linear'],
        ['an explicit scale wins over the data', [1, 2, 1, 500, 3, 1, 2, 800], 'linear', 'linear'],
    ] as const)('pickShadeScale: %s', (_name, values, scale, expected) => {
        expect(pickShadeScale(values, scale)).toBe(expected)
    })

    it('log normalization lifts small counts above linear so the long tail stays visible', () => {
        expect(shadeLevel(2, 1000, 'log')).toBeGreaterThan(shadeLevel(2, 1000, 'linear'))
    })
})
