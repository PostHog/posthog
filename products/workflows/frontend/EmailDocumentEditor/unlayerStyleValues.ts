import { EmailBlockStyle, EmailTextAlign } from '@posthog/email-document/emailDocument'

export function parsePx(value: unknown): number | undefined {
    const number = parseFloat(String(value ?? ''))
    return Number.isFinite(number) ? number : undefined
}

export function align(value: unknown): EmailTextAlign | undefined {
    return value === 'left' || value === 'center' || value === 'right' ? value : undefined
}

export function compact(style: EmailBlockStyle): EmailBlockStyle | null {
    const entries = Object.entries(style).filter(([, value]) => value !== undefined && value !== '')
    return entries.length ? (Object.fromEntries(entries) as EmailBlockStyle) : null
}

export function mostCommon(values: string[]): string {
    const counts = new Map<string, number>()
    for (const value of values) {
        counts.set(value, (counts.get(value) ?? 0) + 1)
    }
    return [...counts.entries()].reduce<[string, number]>(
        (best, entry) => (entry[1] > best[1] ? entry : best),
        ['', 0]
    )[0]
}
