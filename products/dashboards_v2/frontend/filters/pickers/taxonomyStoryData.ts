import type { TaxonomyItem, TaxonomyKind, TaxonomyValuesLoader } from './taxonomy'

/** Made-up lists for stories and tests: a small product's properties, not any real project's. */

const EVENT_PROPERTIES: TaxonomyItem[] = [
    { key: '$current_url', label: 'Current URL', type: 'String', share: 0.97 },
    { key: '$browser', label: 'Browser', type: 'String', share: 0.94 },
    { key: '$os', label: 'OS', type: 'String', share: 0.94 },
    { key: '$device_type', label: 'Device type', type: 'String', share: 0.93 },
    { key: '$geoip_country_name', label: 'Country name', type: 'String', share: 0.88 },
    { key: '$pathname', label: 'Path name', type: 'String', share: 0.81 },
    { key: '$referring_domain', label: 'Referring domain', type: 'String', share: 0.64 },
    { key: '$screen_width', label: 'Screen width', type: 'Numeric', share: 0.61 },
    { key: 'plan', label: 'plan', type: 'String', share: 0.42 },
    { key: 'is_trial', label: 'is_trial', type: 'Boolean', share: 0.31 },
    { key: 'cart_value', label: 'cart_value', type: 'Numeric', share: 0.08 },
    { key: 'coupon_code', label: 'coupon_code', type: 'String', share: 0.004 },
    { key: '$feature/new-checkout', label: 'Feature flag: new-checkout', type: 'String', share: 0.52 },
    { key: '$feature/dark-mode', label: 'Feature flag: dark-mode', type: 'Boolean', share: 0.47 },
    { key: 'signup_source', label: 'signup_source', type: 'String' },
    { key: 'invoice_id', label: 'invoice_id', type: 'String' },
    { key: 'checkout_started_at', label: 'checkout_started_at', type: 'DateTime' },
]

const PERSON_PROPERTIES: TaxonomyItem[] = [
    { key: 'email', label: 'Email', type: 'String', share: 0.72 },
    { key: 'name', label: 'Name', type: 'String', share: 0.66 },
    { key: '$initial_referring_domain', label: 'Initial referring domain', type: 'String', share: 0.58 },
    { key: 'company', label: 'company', type: 'String', share: 0.39 },
    { key: 'plan', label: 'plan', type: 'String', share: 0.37 },
    { key: 'seats', label: 'seats', type: 'Numeric', share: 0.21 },
    { key: 'signed_up_at', label: 'signed_up_at', type: 'DateTime', share: 0.19 },
    { key: 'is_admin', label: 'is_admin', type: 'Boolean' },
]

const COHORTS: TaxonomyItem[] = [
    { key: '1', label: 'Paying customers', count: 1240 },
    { key: '2', label: 'Signed up this month', count: 412 },
    { key: '3', label: 'Power users', count: 96 },
    { key: '4', label: 'Churn risk', count: 58 },
]

function delayed<T>(value: () => T, delayMs: number, signal: AbortSignal): Promise<T> {
    return new Promise((resolve, reject) => {
        const timer = setTimeout(() => resolve(value()), delayMs)
        signal.addEventListener('abort', () => {
            clearTimeout(timer)
            reject(signal.reason)
        })
    })
}

function kind(
    base: Omit<TaxonomyKind, 'load'>,
    items: TaxonomyItem[],
    delayMs: number,
    seenDelayMs = delayMs
): TaxonomyKind {
    const unshared = items.map(({ share: _share, ...item }) => item)
    const shared = items.filter((item) => item.share !== undefined)
    return {
        ...base,
        load: (search, signal) =>
            delayed(
                () => {
                    const term = search.toLowerCase()
                    return {
                        items: unshared.filter((item) => `${item.key} ${item.label}`.toLowerCase().includes(term)),
                    }
                },
                delayMs,
                signal
            ),
        loadSeen: shared.length > 0 ? (signal) => delayed(() => shared, seenDelayMs, signal) : undefined,
    }
}

export function storyKinds({
    delayMs = 0,
    seenDelayMs = delayMs,
    cohorts = true,
}: { delayMs?: number; seenDelayMs?: number; cohorts?: boolean } = {}): TaxonomyKind[] {
    return [
        kind(
            { id: 'event', label: 'Event properties', shortLabel: 'Event', icon: 'event', shareOf: 'recent events' },
            EVENT_PROPERTIES,
            delayMs,
            seenDelayMs
        ),
        kind(
            {
                id: 'person',
                label: 'Person properties',
                shortLabel: 'Person',
                icon: 'person',
                shareOf: 'recent events',
            },
            PERSON_PROPERTIES,
            delayMs,
            seenDelayMs
        ),
        ...(cohorts
            ? [
                  kind(
                      {
                          id: 'cohort',
                          label: 'Cohorts',
                          shortLabel: 'Cohorts',
                          icon: 'cohort',
                          countUnit: { one: 'person', other: 'people' },
                      },
                      COHORTS,
                      delayMs
                  ),
              ]
            : []),
    ]
}

const VALUES: Record<string, { value: string; count: number }[]> = {
    $browser: [
        { value: 'Chrome', count: 5210 },
        { value: 'Safari', count: 2140 },
        { value: 'Firefox', count: 610 },
        { value: 'Edge', count: 402 },
        { value: 'Samsung Internet', count: 88 },
    ],
    $device_type: [
        { value: 'Desktop', count: 6120 },
        { value: 'Mobile', count: 2280 },
        { value: 'Tablet', count: 190 },
    ],
    plan: [
        { value: 'free', count: 3300 },
        { value: 'pro', count: 910 },
        { value: 'enterprise', count: 120 },
    ],
}

export const storyValues: TaxonomyValuesLoader = async ({ kind, item }) =>
    kind === 'event' ? (VALUES[item.key] ?? [{ value: 'example', count: 40 }]) : []
