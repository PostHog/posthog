export function kebabCase(name: string): string {
    return name.replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`)
}

export function joinList(items: readonly string[], conjunction: string): string {
    return items.length < 2 ? items.join('') : `${items.slice(0, -1).join(', ')} ${conjunction} ${items.at(-1)}`
}

export function plural(count: number, noun: string, pluralNoun = `${noun}s`): string {
    return `${count} ${count === 1 ? noun : pluralNoun}`
}

const POSTHOG_NAMESPACE = 'posthog:'

// Skills name PostHog tools and skills as `posthog:<name>`, the PostHog MCP's namespace for them, and the
// MCP tells agents to drop that prefix. hog drops it itself, so an agent can pass a name as a skill writes it.
export function withoutPosthogPrefix(name: string): string {
    return name.startsWith(POSTHOG_NAMESPACE) ? name.slice(POSTHOG_NAMESPACE.length) : name
}
