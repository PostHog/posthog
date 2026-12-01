import type { ChartTheme } from '@posthog/quill-charts'

import { AI_LAB_SHADES, type AiLab, MAIN_LAB_SHADE } from 'lib/components/BrandMark/aiLabShades'
import { RGBToHex, hexToRGB, lightenDarkenColor, toOpaqueHex } from 'lib/utils/colors'
import { hashCodeForString } from 'lib/utils/strings'

import { otherModelsLabel, seriesLab } from './aiLabs'

// Neighboring shades are at most 0.12 apart in lightness (4/3 of a ramp step), so a lab with few models
// stays close to its main shade instead of stretching to the darkest and lightest ends.
const MAX_SHADE_STEP = 4 / 3

const NEUTRAL_LABELS = new Set(['Unknown', 'Other', otherModelsLabel('Other')])

export function labColor(theme: ChartTheme, lab: string): string | undefined {
    return AI_LAB_SHADES[lab as AiLab]?.[MAIN_LAB_SHADE] ?? theme.axisColor
}

/**
 * Colors every model shown on one page. Pass the models in display order, with every model that any
 * chart on the page shows, so that a model has the same color in every chart. Each lab's models spread
 * around its main shade, darkest first. Models without a lab use the theme palette.
 */
export function modelColors(theme: ChartTheme, models: string[]): Map<string, string | undefined> {
    const unique = [...new Set(models)]
    const colors = new Map<string, string | undefined>()
    for (const model of unique) {
        if (NEUTRAL_LABELS.has(model)) {
            colors.set(model, theme.axisColor)
        } else if (seriesLab(model) === 'Other') {
            colors.set(model, theme.colors[hashCodeForString(model) % theme.colors.length] ?? theme.axisColor)
        }
    }
    const labShadeColors = labShades(
        unique.filter((model) => !colors.has(model)),
        (model) => seriesLab(model) as AiLab
    )
    return new Map(unique.map((model) => [model, colors.get(model) ?? labShadeColors.get(model)]))
}

/**
 * Spreads each lab's labels around its main shade, darkest first, in the order given. Labels whose
 * `labOf` is undefined get no color. Pass only the labels a chart shows, so a few series still span the ramp.
 */
export function labShades(labels: string[], labOf: (label: string) => AiLab | undefined): Map<string, string> {
    const byLab = new Map<AiLab, string[]>()
    for (const label of new Set(labels)) {
        const lab = labOf(label)
        if (lab && lab in AI_LAB_SHADES) {
            byLab.set(lab, [...(byLab.get(lab) ?? []), label])
        }
    }
    const colors = new Map<string, string>()
    for (const [lab, labLabels] of byLab) {
        const shades = AI_LAB_SHADES[lab]
        const gaps = labLabels.length - 1
        const step = gaps > 0 ? Math.min((shades.length - 1) / gaps, MAX_SHADE_STEP) : 0
        const first = MAIN_LAB_SHADE - (step * gaps) / 2
        labLabels.forEach((label, rank) => colors.set(label, shadeAt(shades, first + step * rank)))
    }
    return colors
}

function shadeAt(shades: readonly string[], position: number): string {
    const clamped = Math.min(Math.max(position, 0), shades.length - 1)
    const lower = Math.floor(clamped)
    const fraction = clamped - lower
    if (fraction === 0) {
        return shades[lower]
    }
    const from = hexToRGB(shades[lower])
    const to = hexToRGB(shades[lower + 1])
    const mix = (a: number, b: number): number => Math.round(a + (b - a) * fraction)
    return RGBToHex(`rgb(${mix(from.r, to.r)},${mix(from.g, to.g)},${mix(from.b, to.b)})`)
}

export function shadeColor(base: string | undefined, pct: number): string | undefined {
    if (!base) {
        return undefined
    }
    const hex = toOpaqueHex(base)
    return /^#[\da-f]{3}([\da-f]{3})?$/i.test(hex) ? lightenDarkenColor(hex, pct) : base
}
