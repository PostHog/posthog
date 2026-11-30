import { block, colorCode, type Background } from './draw'
import { LOGO_ART, type LogoCell } from './logo-art'

const FULL_COLOR = 24
const RESET = '\x1b[0m'

function drawCell([glyph, front, back]: LogoCell): string {
    if (glyph === ' ') {
        return back ? block(back, FULL_COLOR) : ' '
    }
    // Some fonts leave a gap around a full block, so it's drawn as a colored space.
    if (glyph === '█' && front) {
        return block(front, FULL_COLOR)
    }
    const foreground = front ? colorCode('fg', front, FULL_COLOR) : ''
    const background = back ? colorCode('bg', back, FULL_COLOR) : ''
    return `${foreground}${background}${glyph}${RESET}`
}

// The logomark, 5 lines tall. Its gradients need millions of colors. A light terminal gets the
// full-color logomark, and a dark one the cream version, where the black head would vanish.
export function logo(background: Background): string[] {
    return LOGO_ART[background].map((row) => row.map(drawCell).join(''))
}
