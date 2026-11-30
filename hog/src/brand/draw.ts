import { LOGO_ART, type LogoCell } from './logo-art'

export type Background = 'dark' | 'light'

// The number of colors the terminal shows, as bits: 24 for millions, 8 for 256. Less draws nothing.
export type ColorDepth = number

type Rgb = readonly [number, number, number]

const BLUE: Rgb = [0x1d, 0x4a, 0xff]
const ORANGE: Rgb = [0xf5, 0x4e, 0x00]
const YELLOW: Rgb = [0xf9, 0xbd, 0x2b]
const INK: Rgb = [0x1d, 0x1f, 0x27]
const CREAM: Rgb = [0xee, 0xef, 0xe9]
// Shows on both dark and light terminals, for drawings that don't know the background.
const STONE: Rgb = [0x9e, 0xa0, 0x96]

const ESC = '\x1b['
const RESET = `${ESC}0m`

function hex(color: string): Rgb {
    return [1, 3, 5].map((start) => Number.parseInt(color.slice(start, start + 2), 16)) as unknown as Rgb
}

// The nearest color of the 6x6x6 cube in the 256-color palette.
function cubeStep(value: number): number {
    return value < 48 ? 0 : value < 115 ? 1 : Math.min(5, Math.floor((value - 35) / 40))
}

function color(layer: 'fg' | 'bg', [r, g, b]: Rgb, depth: ColorDepth): string {
    const code = layer === 'fg' ? 38 : 48
    return depth >= 24
        ? `${ESC}${code};2;${r};${g};${b}m`
        : `${ESC}${code};5;${16 + 36 * cubeStep(r) + 6 * cubeStep(g) + cubeStep(b)}m`
}

export function canDrawColors(depth: ColorDepth): boolean {
    return depth >= 8
}

// The four colors of PostHog's logo, as livestream draws them in its status bar. The last one is near
// black, which a dark terminal would swallow, so it turns cream there.
export function strip(depth: ColorDepth, background: Background | undefined): string {
    const last = background === 'dark' ? CREAM : INK
    return [BLUE, ORANGE, YELLOW, last].map((rgb) => `${color('bg', rgb, depth)} ${RESET}`).join('')
}

function drawCell([glyph, front, back]: LogoCell): string {
    if (glyph === ' ') {
        return back ? `${color('bg', hex(back), 24)} ${RESET}` : ' '
    }
    // Some fonts leave a gap around a full block, so it's drawn as a colored space.
    if (glyph === '█' && front) {
        return `${color('bg', hex(front), 24)} ${RESET}`
    }
    return `${front ? color('fg', hex(front), 24) : ''}${back ? color('bg', hex(back), 24) : ''}${glyph}${RESET}`
}

// The logomark, 5 lines tall. Its gradients need millions of colors, and the version depends on the
// background: the full-color one on a light terminal, and a cream one on a dark terminal, where the
// black head would vanish.
export function logo(background: Background): string[] {
    return LOGO_ART[background].map((row) => row.map(drawCell).join(''))
}

export const LOGO_HEAD_COLUMN = 12

export function beside(image: readonly string[], text: readonly string[], from = 0, gap = 3): string[] {
    const width = LOGO_ART.light[0]?.length ?? 0
    const height = Math.max(image.length, from + text.length)
    return Array.from({ length: height }, (_, index) => {
        const left = image[index] ?? ' '.repeat(width)
        const right = text[index - from]
        return right ? `${left}${' '.repeat(gap)}${right}` : left
    })
}

export function wrap(text: string, width: number): string[] {
    const lines: string[] = []
    let line = ''
    for (const word of text.split(/\s+/).filter(Boolean)) {
        if (line && line.length + 1 + word.length > width) {
            lines.push(line)
            line = word
        } else {
            line = line ? `${line} ${word}` : word
        }
    }
    if (line) {
        lines.push(line)
    }
    return lines.length > 0 ? lines : ['']
}

// With `tail`, the bottom edge opens at that column and a tail points down from it.
export function bubble(lines: readonly string[], tail?: number): string[] {
    const textWidth = Math.max(...lines.map((line) => [...line].length))
    // The tail needs the corner on each side of its opening, plus one column of edge after it.
    const inner = Math.max(textWidth + 2, tail === undefined ? 0 : tail + 3)
    const top = `╭${'─'.repeat(inner)}╮`
    const body = lines.map((line) => `│ ${line}${' '.repeat(inner - 1 - [...line].length)}│`)
    if (tail === undefined) {
        return [top, ...body, `╰${'─'.repeat(inner)}╯`]
    }
    const bottom = `╰${'─'.repeat(tail - 1)}╮ ╭${'─'.repeat(inner - tail - 2)}╯`
    return [top, ...body, bottom, `${' '.repeat(tail)}│╱`]
}

const BAR_HEIGHTS = '▁▂▃▄▅▆▇█'
const SPINNER_COLORS: Rgb[] = [BLUE, ORANGE, YELLOW, STONE]
const CHART_FRAMES = 12

export function spinnerFrames(style: 'strip' | 'chart', depth: ColorDepth): string[] {
    if (style === 'strip') {
        return SPINNER_COLORS.map((_, shift) =>
            SPINNER_COLORS.map((_, index) => {
                const rgb = SPINNER_COLORS[(index + shift) % SPINNER_COLORS.length] ?? BLUE
                return `${color('bg', rgb, depth)} ${RESET}`
            }).join('')
        )
    }
    return Array.from({ length: CHART_FRAMES }, (_, frame) =>
        SPINNER_COLORS.map((rgb, index) => {
            const wave = Math.sin((2 * Math.PI * (frame + index * 2)) / CHART_FRAMES)
            const height = BAR_HEIGHTS[Math.round(3.5 + 3.5 * wave)] ?? '▄'
            return `${color('fg', rgb, depth)}${height}${RESET}`
        }).join('')
    )
}
