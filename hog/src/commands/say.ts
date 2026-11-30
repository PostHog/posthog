import { bubble, LOGO_HEAD_COLUMN, wrap } from '@/brand/draw'
import { defineCommand } from '@/core/command'
import { escapeControls } from '@/core/output'

const DEFAULT_TEXT = "Hi, I'm hog, the PostHog command line."
const BUBBLE_WIDTH = 40

export default defineCommand({
    description: 'Have the PostHog hedgehog say something',
    args: {
        words: { description: 'What to say', optional: true, variadic: true },
    },
    examples: ['hog say "Your first event arrived"'],
    hidden: true,
    logo: true,

    run({ args }) {
        const words = (args.words as string[] | undefined) ?? []
        return { text: words.join(' ').trim() || DEFAULT_TEXT }
    },

    // Without the logo, the bubble stands alone, with no tail pointing at nothing.
    human({ result, out }) {
        const lines = wrap(escapeControls(result.text), BUBBLE_WIDTH)
        const logo = out.logo()
        out.line((logo ? [...bubble(lines, LOGO_HEAD_COLUMN), ...logo] : bubble(lines)).join('\n'))
    },

    agent({ result, out }) {
        out.json(result)
    },
})
