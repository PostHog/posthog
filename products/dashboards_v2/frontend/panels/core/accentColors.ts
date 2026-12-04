/** The named colors a person can pick for a tile background or a tab. Plain data, so a saved document can be checked without React. */
export const ACCENT_COLOR_KEYS = ['blue', 'green', 'yellow', 'red', 'purple'] as const

export type AccentColor = (typeof ACCENT_COLOR_KEYS)[number]

/** Each is a theme color, so it follows light and dark mode. A host can replace one through `AppearanceProvider`. */
export const ACCENT_COLORS: Record<AccentColor, { label: string; css: string }> = {
    blue: { label: 'Blue', css: 'var(--color-blue-500)' },
    green: { label: 'Green', css: 'var(--color-green-500)' },
    yellow: { label: 'Yellow', css: 'var(--color-yellow-500)' },
    red: { label: 'Red', css: 'var(--color-red-500)' },
    purple: { label: 'Purple', css: 'var(--color-purple-500)' },
}

/** A custom color is saved as a hex code, so it can be checked as plain data. */
export const HEX_COLOR = /^#[0-9a-f]{6}$/i

function isAccentColor(color: string): color is AccentColor {
    return (ACCENT_COLOR_KEYS as readonly string[]).includes(color)
}

export function accentColorVar(color: AccentColor): string {
    return `--dv2-accent-${color}`
}

/**
 * A named color as a CSS variable, so a host's own accent colors apply without any tile reading them; any other saved
 * color as it is.
 */
export function colorCss(color: string): string {
    return isAccentColor(color) ? `var(${accentColorVar(color)}, ${ACCENT_COLORS[color].css})` : color
}
