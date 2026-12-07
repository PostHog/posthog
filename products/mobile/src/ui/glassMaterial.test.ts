import { blurTintWash, fillOverWash, type GlassVariant, glassMaterial } from './glassMaterial'
import { themes } from './theme'

const alphaOf = (color: string): number => Number.parseInt(color.slice(7, 9), 16) / 255

describe('glassMaterial', () => {
    test.each(
        (['regular', 'accent', 'thick'] as GlassVariant[]).flatMap((variant) =>
            (['light', 'dark'] as const).map((scheme) => [variant, scheme] as const)
        )
    )('%s glass in %s keeps text legible where the platform cannot blur', (variant, scheme) => {
        const material = glassMaterial(variant, themes[scheme])
        expect(alphaOf(material.solidFill)).toBeGreaterThanOrEqual(0.9)
        expect(alphaOf(material.solidFill)).toBeGreaterThan(alphaOf(material.fill))
    })

    test.each(['light', 'dark'] as const)('Android %s glass reduces backdrop bleed beneath foregrounds', (scheme) => {
        const theme = themes[scheme]
        for (const variant of ['regular', 'accent', 'thick'] as const) {
            const material = glassMaterial(variant, theme, true)
            expect(alphaOf(material.fill)).toBeGreaterThan(alphaOf(glassMaterial(variant, theme).fill))
            expect(alphaOf(material.fill)).toBeLessThan(alphaOf(material.solidFill))
        }
    })

    test.each([
        ['regular light', '#FFFFFF38', 16, 'light'],
        ['thick dark', '#23262EB8', 63, 'dark'],
    ] as const)(
        '%s covers the backdrop as much over a tinted native blur as on its own',
        (_, fill, intensity, scheme) => {
            const wash = blurTintWash(intensity, scheme)
            const combined = 1 - (1 - wash) * (1 - alphaOf(fillOverWash(fill, wash)))
            expect(combined).toBeCloseTo(alphaOf(fill), 2)
        }
    )
})
