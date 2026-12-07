import type { Theme } from './theme'

export type GlassVariant = 'regular' | 'accent' | 'selection' | 'thick' | 'clear'

export interface GlassMaterial {
    /** Fill over the blurred backdrop. */
    fill: string
    /** Fill where the platform cannot blur. Opaque enough that text stays legible over busy content. */
    solidFill: string
    /** Sheen from the top left and caustic light at the bottom, as a CSS background image. */
    sheen: string
    /** Bright top edge, darker bottom edge, edge glow and soft inner shadow, as inset box shadows. */
    edges: string
    /** Hair outline and drop shadow, as outset box shadows. */
    shadow: string
    /** White opacity of the specular rim at the top-left and bottom-right corners, or null for no rim. */
    rim: { start: number; end: number } | null
    /** Gaussian blur of the backdrop in points. 0 for surfaces that sit on other glass and never blur. */
    blur: number
    saturate: number
    brightness: number
}

/** Appends an alpha channel to a `#RRGGBB` color. */
export function withAlpha(hex: string, alpha: number): string {
    const channel = Math.round(Math.min(1, Math.max(0, alpha)) * 255)
    return `${hex.slice(0, 7)}${channel.toString(16).padStart(2, '0').toUpperCase()}`
}

const WHITE = '#FFFFFF'
const BLACK = '#000000'
// Warm shadows keep the light scheme's edges from reading as gray smudges on the warm background.
const WARM_EDGE = '#3C3014'
const WARM_INNER = '#463C1E'
const WARM_DROP = '#2D240C'

interface Light {
    sheen: number
    caustic: number
    top: string
    bottom: string
    glow: string
    inner: string
    hair: string
    drop: string
    rim: { start: number; end: number }
    blur: number
    saturate: number
    brightness: number
}

const SCHEME_LIGHT: Record<Theme['scheme'], Light> = {
    light: {
        sheen: 0.14,
        caustic: 0.2,
        top: withAlpha(WHITE, 0.95),
        bottom: withAlpha(WARM_EDGE, 0.16),
        glow: withAlpha(WHITE, 0.42),
        inner: withAlpha(WARM_INNER, 0.12),
        hair: withAlpha(WARM_EDGE, 0.14),
        drop: `0px 10px 26px -10px ${withAlpha(WARM_DROP, 0.28)}, 0px 2px 5px -1px ${withAlpha(WARM_DROP, 0.1)}`,
        rim: { start: 1, end: 0.7 },
        blur: 3.5,
        saturate: 2.4,
        brightness: 1.05,
    },
    dark: {
        sheen: 0.07,
        caustic: 0.05,
        top: withAlpha(WHITE, 0.3),
        bottom: withAlpha(BLACK, 0.45),
        glow: withAlpha(WHITE, 0.1),
        inner: withAlpha(BLACK, 0.3),
        hair: withAlpha(WHITE, 0.07),
        drop: `0px 16px 34px -12px ${withAlpha(BLACK, 0.7)}, 0px 3px 8px -2px ${withAlpha(BLACK, 0.35)}`,
        rim: { start: 0.55, end: 0.16 },
        blur: 4.5,
        saturate: 2,
        brightness: 1.15,
    },
}

const REGULAR_FILL: Record<Theme['scheme'], number> = { light: 0.22, dark: 0.42 }
const ANDROID_REGULAR_FILL: Record<Theme['scheme'], number> = { light: 0.76, dark: 0.82 }

// Selected slot fills: the accent mixed with a little white, then made translucent so the bar shows through.
const SELECTION_FILL: Record<Theme['scheme'], string> = {
    light: withAlpha('#FF9F80', 0.51),
    dark: withAlpha('#F8AD39', 0.33),
}

const SELECTION_INK: Record<Theme['scheme'], string> = {
    light: '#B62200',
    dark: '#FFD053',
}

/** Icon color on the selected slot: a deeper accent in light, a paler one in dark, so it reads on the tint. */
export function glassSelectionInk(scheme: Theme['scheme']): string {
    return SELECTION_INK[scheme]
}

function compose(fill: string, solidFill: string, light: Light): GlassMaterial {
    return {
        fill,
        solidFill,
        sheen:
            `radial-gradient(130% 80% at 28% -10%, ${withAlpha(WHITE, light.sheen)}, ${withAlpha(WHITE, 0)} 60%), ` +
            `linear-gradient(to top, ${withAlpha(WHITE, light.caustic)}, ${withAlpha(WHITE, 0)} 35%)`,
        edges: [
            `inset 0px 1.5px 0px -0.5px ${light.top}`,
            `inset 0px -1.5px 0px -0.5px ${light.bottom}`,
            `inset 0px 0px 7px 0px ${light.glow}`,
            `inset 0px -10px 14px -12px ${light.inner}`,
        ].join(', '),
        shadow: `0px 0px 0px 0.5px ${light.hair}, ${light.drop}`,
        rim: light.rim,
        blur: light.blur,
        saturate: light.saturate,
        brightness: light.brightness,
    }
}

export function glassMaterial(variant: GlassVariant, { colors, scheme }: Theme, android = false): GlassMaterial {
    const base = SCHEME_LIGHT[scheme]
    switch (variant) {
        case 'accent':
            return compose(
                withAlpha(colors.accent, android ? 0.94 : 0.82),
                withAlpha(colors.accent, android ? 0.98 : 0.94),
                {
                    ...base,
                    sheen: android ? 0.19 : 0.32,
                    top: withAlpha(WHITE, 0.7),
                    bottom: withAlpha(BLACK, 0.18),
                    glow: withAlpha(WHITE, 0.28),
                    rim: { start: 0.9, end: 0.35 },
                    blur: 4,
                    saturate: 1.8,
                    brightness: 1.05,
                }
            )
        case 'thick':
            // Menus, sheets, toasts and the composer carry rows of text, so they take more fill and a wider blur.
            return compose(
                withAlpha(colors.surface, android ? 0.9 : scheme === 'dark' ? 0.72 : 0.64),
                withAlpha(colors.surface, 0.96),
                {
                    ...base,
                    drop:
                        scheme === 'dark'
                            ? `0px 24px 50px -12px ${withAlpha(BLACK, 0.75)}, 0px 3px 8px -2px ${withAlpha(BLACK, 0.35)}`
                            : base.drop,
                    blur: 14,
                    saturate: 1.9,
                    brightness: 1.04,
                }
            )
        case 'clear':
            // Over media in either scheme: white light, a darkened backdrop and a dark shadow.
            return compose(withAlpha(WHITE, 0.07), withAlpha(BLACK, 0.64), {
                ...SCHEME_LIGHT.dark,
                sheen: 0.16,
                top: withAlpha(WHITE, 0.55),
                bottom: withAlpha(BLACK, 0.35),
                glow: withAlpha(WHITE, 0.16),
                inner: withAlpha(BLACK, 0.25),
                hair: withAlpha(WHITE, 0.1),
                drop: `0px 12px 30px -12px ${withAlpha(BLACK, 0.55)}`,
                rim: { start: 0.75, end: 0.28 },
                blur: 5,
                saturate: 1.8,
                brightness: 0.72,
            })
        case 'selection':
            return {
                fill: SELECTION_FILL[scheme],
                solidFill: SELECTION_FILL[scheme],
                sheen: `radial-gradient(120% 90% at 30% 0%, ${withAlpha(WHITE, 0.28)}, ${withAlpha(WHITE, 0)} 60%)`,
                edges: [
                    `inset 0px 0px 0px 1px ${withAlpha(colors.accent, 0.45)}`,
                    `inset 1px 1.5px 0px 0px ${withAlpha(WHITE, 0.55)}`,
                    `inset 0px -1px 0px 0px ${withAlpha(colors.accent, 0.4)}`,
                ].join(', '),
                shadow: `0px 2px 8px -3px ${withAlpha(colors.accent, 0.45)}`,
                rim: null,
                blur: 0,
                saturate: 1,
                brightness: 1,
            }
        default:
            return compose(
                withAlpha(colors.surface, (android ? ANDROID_REGULAR_FILL : REGULAR_FILL)[scheme]),
                withAlpha(colors.surface, 0.9),
                android ? { ...base, blur: 6 } : base
            )
    }
}

/** Opacity of the wash that expo-blur's `light` and `dark` tints draw over the blur at an intensity. */
export function blurTintWash(intensity: number, scheme: Theme['scheme']): number {
    return ((scheme === 'dark' ? 0.69 : 0.78) * Math.min(intensity, 100)) / 100
}

/**
 * The fill to draw over a native blur whose tint already adds a wash, so the two together cover the backdrop as
 * much as `fill` alone would.
 */
export function fillOverWash(fill: string, wash: number): string {
    const alpha = Number.parseInt(fill.slice(7, 9) || 'FF', 16) / 255
    return withAlpha(fill, Math.max(0, 1 - (1 - alpha) / (1 - wash)))
}
