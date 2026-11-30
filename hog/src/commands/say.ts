import { defineCommand } from '@/core/command'
import { escapeControls } from '@/core/output'

const DEFAULT_TEXT = "Hi, I'm hog, the PostHog command line."
const BUBBLE_WIDTH = 40
// Where the hedgehog's head starts in the logo, so the tail points at it.
const HEAD_COLUMN = 12

function wrap(text: string, width: number): string[] {
    const lines: string[] = []
    let line = ''
    for (const word of text.split(/\s+/).filter(Boolean)) {
        if (line && Bun.stringWidth(`${line} ${word}`) > width) {
            lines.push(line)
            line = word
        } else {
            line = line ? `${line} ${word}` : word
        }
    }
    return [...lines, line]
}

// A speech bubble with rounded corners. With `tail`, the bottom edge opens at that column and a tail
// points down from it.
function bubble(lines: readonly string[], tail?: number): string[] {
    const textWidth = Math.max(...lines.map((line) => Bun.stringWidth(line)))
    // The tail needs the corner on each side of its opening, plus one column of edge after it.
    const inner = Math.max(textWidth + 2, tail === undefined ? 0 : tail + 3)
    const top = `╭${'─'.repeat(inner)}╮`
    const body = lines.map((line) => `│ ${line}${' '.repeat(inner - 1 - Bun.stringWidth(line))}│`)
    if (tail === undefined) {
        return [top, ...body, `╰${'─'.repeat(inner)}╯`]
    }
    const bottom = `╰${'─'.repeat(tail - 1)}╮ ╭${'─'.repeat(inner - tail - 2)}╯`
    return [top, ...body, bottom, `${' '.repeat(tail)}│╱`]
}

export default defineCommand({
    description: 'Have the PostHog hedgehog say something',
    args: {
        words: { description: 'What to say', optional: true, variadic: true },
    },
    examples: ['hog say "Your first event arrived"'],
    hidden: true,
    logo: () => true,

    run({ args }) {
        return { text: args.words.join(' ').trim() || DEFAULT_TEXT }
    },

    // Without the logo, the bubble stands alone, with no tail pointing at nothing.
    human({ result, out }) {
        const lines = wrap(escapeControls(result.text), BUBBLE_WIDTH)
        const logo = out.logo()
        out.line((logo ? [...bubble(lines, HEAD_COLUMN), ...logo] : bubble(lines)).join('\n'))
    },

    agent({ result, out }) {
        out.json(result)
    },
})
