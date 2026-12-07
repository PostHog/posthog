import type { HomeEvent } from '../../../apps/home-data'

export const LATEST_EVENTS_LIMIT = 30
export const ACTIVE_POLL_MS = 10_000
export const QUIET_POLL_MS = 30_000
export const QUIET_AFTER_POLLS = 5

export interface EventMerge {
    events: HomeEvent[]
    added: string[]
}

function newestFirst(a: HomeEvent, b: HomeEvent): number {
    return Date.parse(b.timestamp) - Date.parse(a.timestamp) || (a.uuid < b.uuid ? 1 : a.uuid > b.uuid ? -1 : 0)
}

export function mergeEvents(current: HomeEvent[], incoming: HomeEvent[], limit = LATEST_EVENTS_LIMIT): EventMerge {
    const known = new Set(current.map((event) => event.uuid))
    const fresh = new Map<string, HomeEvent>()
    for (const event of incoming) {
        if (!known.has(event.uuid)) {
            fresh.set(event.uuid, event)
        }
    }
    const events = [...current, ...fresh.values()].sort(newestFirst).slice(0, limit)
    const kept = new Set(events.map((event) => event.uuid))
    return { events, added: [...fresh.keys()].filter((uuid) => kept.has(uuid)) }
}

export function nextQuietPolls(quietPolls: number, added: number): number {
    return added > 0 ? 0 : quietPolls + 1
}

// While the page waits for a first event it keeps the fast pace, because the copy promises it shows up within seconds.
export function eventPollDelay(quietPolls: number, listening: boolean): number {
    return !listening && quietPolls >= QUIET_AFTER_POLLS ? QUIET_POLL_MS : ACTIVE_POLL_MS
}

export function revisionMoved(previous: number | null, next: number): boolean {
    return previous !== null && previous !== next
}

const EVENT_LABELS: Record<string, string> = {
    $pageview: 'Pageview',
    $pageleave: 'Page leave',
    $autocapture: 'Autocapture',
    $screen: 'Screen view',
    $identify: 'Identify',
    $rageclick: 'Rage click',
    $dead_click: 'Dead click',
    $exception: 'Exception',
    $web_vitals: 'Web vitals',
    $feature_flag_called: 'Feature flag called',
    $groupidentify: 'Group identify',
    $set: 'Set person properties',
}

export function eventLabel(event: string): string {
    if (!event.startsWith('$')) {
        return event
    }
    const known = EVENT_LABELS[event]
    if (known) {
        return known
    }
    const words = event.slice(1).replace(/_/g, ' ').trim()
    const spoken = words.replace(/^ai\b/i, 'AI')
    return spoken.charAt(0).toUpperCase() + spoken.slice(1)
}

export function urlPath(url: string | null): string | null {
    if (!url) {
        return null
    }
    try {
        const parsed = new URL(url)
        return `${parsed.pathname}${parsed.hash.startsWith('#/') ? parsed.hash : ''}` || '/'
    } catch {
        return url
    }
}

export function isLocalhostUrl(url: string | null): boolean {
    if (!url) {
        return false
    }
    try {
        const host = new URL(url).hostname
        return host === 'localhost' || host.endsWith('.localhost') || host === '127.0.0.1' || host === '[::1]'
    } catch {
        return false
    }
}

export function countryFlag(countryCode: string | null): string | null {
    const code = countryCode?.toUpperCase()
    if (!code || !/^[A-Z]{2}$/.test(code)) {
        return null
    }
    return String.fromCodePoint(...[...code].map((letter) => 0x1f1e6 + letter.charCodeAt(0) - 65))
}

const COUNTRY_NAMES = new Intl.DisplayNames(['en'], { type: 'region' })

export function countryName(countryCode: string | null): string | null {
    if (!countryCode || !/^[A-Za-z]{2}$/.test(countryCode)) {
        return null
    }
    try {
        return COUNTRY_NAMES.of(countryCode.toUpperCase()) ?? null
    } catch {
        return null
    }
}

export function timeAgo(timestamp: string, now: number): string {
    const seconds = Math.floor((now - Date.parse(timestamp)) / 1000)
    if (Number.isNaN(seconds)) {
        return ''
    }
    if (seconds < 5) {
        return 'Just now'
    }
    if (seconds < 60) {
        return `${seconds}s ago`
    }
    if (seconds < 3600) {
        return `${Math.floor(seconds / 60)}m ago`
    }
    if (seconds < 86_400) {
        return `${Math.floor(seconds / 3600)}h ago`
    }
    return `${Math.floor(seconds / 86_400)}d ago`
}
