export type Background = 'dark' | 'light'

// `strip` rotates the strip's colors, for waiting on a person or a transfer. `chart` is a tiny bar
// chart in them, for waiting on a query.
export type SpinnerStyle = 'strip' | 'chart'

const BLUE = '#1d4aff'
const ORANGE = '#f54e00'
const YELLOW = '#f9bd2b'
const INK = '#1d1f27'
const CREAM = '#eeefe9'

const RESET = '\x1b[0m'

// `depth` is the terminal's color depth in bits: 24 for millions of colors, 8 for 256. Bun.color only
// writes foreground codes, so a background code swaps the 38 for 48.
export function colorCode(layer: 'fg' | 'bg', color: string, depth: number): string {
    const code = Bun.color(color, depth >= 24 ? 'ansi-16m' : 'ansi-256') ?? ''
    return layer === 'fg' ? code : code.replace('\x1b[38;', '\x1b[48;')
}

export function block(color: string, depth: number): string {
    return `${colorCode('bg', color, depth)} ${RESET}`
}

export function canDrawColors(depth: number): boolean {
    return depth >= 8
}

// The four colors of PostHog's logo, as livestream draws them in its status bar. The last one is near
// black, which a dark terminal would swallow, so it turns cream there.
function stripColors(background: Background | undefined): string[] {
    return [BLUE, ORANGE, YELLOW, background === 'dark' ? CREAM : INK]
}

export function strip(depth: number, background: Background | undefined): string {
    return stripColors(background)
        .map((color) => block(color, depth))
        .join('')
}

const BAR_HEIGHTS = '▁▂▃▄▅▆▇█'
const CHART_FRAMES = 12

export function spinnerFrames(style: SpinnerStyle, depth: number, background: Background | undefined): string[] {
    const colors = stripColors(background)
    if (style === 'strip') {
        return colors.map((_, shift) =>
            [...colors.slice(shift), ...colors.slice(0, shift)].map((color) => block(color, depth)).join('')
        )
    }
    return Array.from({ length: CHART_FRAMES }, (_, frame) =>
        colors
            .map((color, index) => {
                const wave = Math.sin((2 * Math.PI * (frame + index * 2)) / CHART_FRAMES)
                const height = BAR_HEIGHTS[Math.round(3.5 + 3.5 * wave)] ?? '▄'
                return `${colorCode('fg', color, depth)}${height}${RESET}`
            })
            .join('')
    )
}
