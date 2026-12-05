import geminiLogo from 'lib/components/AgentPromptButton/logos/gemini.svg'

export interface ServiceAccountLogo {
    src: string
    /** The mark is a single dark color, so it needs inverting to stay visible on a dark surface. */
    invertInDark: boolean
}

// Each pattern matches at the start of a word, so a name like "precursor" does not match Cursor.
const KNOWN_AGENT_LOGOS: [RegExp, ServiceAccountLogo][] = [
    [/\b(claude|anthropic)/i, { src: '/static/services/anthropic.svg', invertInDark: true }],
    [/\b(openai|chatgpt|codex|gpt)/i, { src: '/static/services/openai.svg', invertInDark: true }],
    [/\b(gemini|jules)/i, { src: geminiLogo, invertInDark: false }],
    [/\bcursor/i, { src: '/static/services/cursor.svg', invertInDark: true }],
    [/\bdevin/i, { src: '/static/services/devin_ai.png', invertInDark: true }],
    [/\b(mistral|le chat)/i, { src: '/static/services/mistral_ai.svg', invertInDark: false }],
]

export function serviceAccountLogo(name: string): ServiceAccountLogo | null {
    return KNOWN_AGENT_LOGOS.find(([pattern]) => pattern.test(name))?.[1] ?? null
}
