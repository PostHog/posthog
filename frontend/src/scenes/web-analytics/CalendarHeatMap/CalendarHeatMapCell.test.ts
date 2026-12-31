import { rgb } from 'd3'

import { contrastRatio, gradateColor, mixHexColors } from 'lib/utils/colors'

import { getBackgroundAndTextColor } from './CalendarHeatMapCell'

describe('getBackgroundAndTextColor', () => {
    const backgroundColor = '#1d4aff'
    const surfaceColor = '#ffffff'

    it.each([0, 1])('distinguishes low counts below a spike with minimum %i', (minValue) => {
        const colors = [3, 15].map((value) =>
            getBackgroundAndTextColor({ values: { value, minValue, maxValue: 100 }, backgroundColor, surfaceColor })
        )

        expect(colors[0].backgroundColor).not.toEqual(colors[1].backgroundColor)
        expect(rgb(colors[0].backgroundColor).opacity).toBeLessThan(rgb(colors[1].backgroundColor).opacity)
    })

    it.each([
        { value: 0, minValue: 0, maxValue: 0, strength: 0.1 },
        { value: 2, minValue: 2, maxValue: 100, strength: 0.1 },
        { value: 100, minValue: 2, maxValue: 100, strength: 1 },
        { value: 5, minValue: 5, maxValue: 5, strength: 1 },
    ])('keeps the endpoint color for $value in [$minValue, $maxValue]', ({ strength, ...values }) => {
        expect(getBackgroundAndTextColor({ values, backgroundColor, surfaceColor }).backgroundColor).toBe(
            gradateColor(backgroundColor, strength, 0.1)
        )
    })

    it.each([
        { surface: '#ffffff', palette: '#1d4aff' },
        { surface: '#232429', palette: '#00ffff' },
    ])('keeps labels readable across the $palette gradient on $surface', ({ surface, palette }) => {
        const textColors = new Set<string>()
        for (const value of [0, 3, 15, 35, 38, 41, 100]) {
            const cell = getBackgroundAndTextColor({
                values: { value, minValue: 1, maxValue: 100 },
                backgroundColor: palette,
                surfaceColor: surface,
            })
            const fill = rgb(cell.backgroundColor)
            const composite = mixHexColors(surface, fill.formatHex(), fill.opacity)
            const text = cell.color === 'var(--text-3000)' ? (surface === '#ffffff' ? '#111' : '#fff') : cell.color
            expect(contrastRatio(composite, text)).toBeGreaterThanOrEqual(4.5)
            textColors.add(cell.color)
        }
        expect(textColors.size).toBe(2)
    })
})
