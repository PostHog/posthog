/** What a taxonomy picker lists: event properties, person properties, cohorts, or any other kind a host offers. */

export type TaxonomyValueType = 'String' | 'Numeric' | 'Boolean' | 'DateTime'

export type TaxonomyItem = {
    key: string
    label: string
    type?: TaxonomyValueType
    /** The share of a recent sample that has this key set, from 0 to 1. Items with a share were seen recently. */
    share?: number
    /** A size to show in place of a share, such as the people in a cohort. */
    count?: number
}

export type TaxonomyKind = {
    id: string
    /** Names the kind in its section, such as "Event properties". */
    label: string
    /** Names the kind on its tab, such as "Event". */
    shortLabel: string
    icon?: 'event' | 'person' | 'cohort' | 'group' | 'session'
    /**
     * The kind's items for `search`. With an empty search, the items to suggest, most useful first, with a `share`
     * on the ones seen recently. With a search, the items whose name matches, which may go beyond the suggestions.
     */
    load: (search: string, signal: AbortSignal) => Promise<TaxonomyItem[]>
    /** What a share is a share of, such as "recent events". */
    shareOf?: string
    /** Its count's unit, such as "people". */
    countUnit?: string
}

export type TaxonomyPick = { kind: string; item: TaxonomyItem }

/** One value of an item and how often it appears, for the details beside the list. */
export type TaxonomyValue = { value: string; count?: number }

export type TaxonomyValuesLoader = (pick: TaxonomyPick, signal: AbortSignal) => Promise<TaxonomyValue[]>

/** Rows per kind on the All tab: a glance at each kind, with a link to the rest. */
export const ALL_TAB_ROWS = 6
/** Rows per kind on the All tab while searching, when the matches matter more than the glance. */
export const ALL_TAB_ROWS_SEARCHING = 25

/** A feature flag's property. A busy project has thousands, which would bury every other property. */
export function isFeatureFlagKey(key: string): boolean {
    return key.startsWith('$feature/') || key.startsWith('$feature_enrollment/')
}

export function matchesSearch(item: TaxonomyItem, search: string): boolean {
    const term = search.trim().toLowerCase()
    return !term || item.key.toLowerCase().includes(term) || item.label.toLowerCase().includes(term)
}

export type RankedKind = {
    /** Picked lately, in the order they were picked. */
    recent: TaxonomyItem[]
    /** Seen in the recent sample, busiest first. */
    seen: TaxonomyItem[]
    /** Defined but not in the sample. */
    other: TaxonomyItem[]
    /** Feature flag properties, kept apart unless the search reaches them. */
    flags: TaxonomyItem[]
    /** Everything that matches, flags included. */
    total: number
}

/**
 * Orders one kind's items for the list. `suggested` are the items loaded with no search, `searched` the ones the
 * server found for the search, which may hold names the suggestions don't. A searched item keeps the share its
 * suggestion had, so a match never loses its number.
 */
export function rankKind(
    suggested: TaxonomyItem[],
    searched: TaxonomyItem[],
    search: string,
    recentKeys: string[]
): RankedKind {
    const byKey = new Map<string, TaxonomyItem>()
    for (const item of [...suggested, ...searched]) {
        const known = byKey.get(item.key)
        byKey.set(item.key, known ? { ...item, ...known, type: known.type ?? item.type } : item)
    }
    const matching = [...byKey.values()].filter((item) => matchesSearch(item, search))
    const searching = search.trim() !== ''
    const flags = searching ? [] : matching.filter((item) => isFeatureFlagKey(item.key))
    const listed = searching ? matching : matching.filter((item) => !isFeatureFlagKey(item.key))
    const recent = recentKeys.flatMap((key) => listed.filter((item) => item.key === key))
    const rest = listed.filter((item) => !recentKeys.includes(item.key))
    const seen = rest
        .filter((item) => item.share !== undefined || item.count !== undefined)
        .sort((a, b) => (b.share ?? 0) - (a.share ?? 0) || (b.count ?? 0) - (a.count ?? 0))
    const other = rest.filter((item) => item.share === undefined && item.count === undefined)
    return { recent, seen, other, flags, total: matching.length }
}

/** A share as a short percentage: "84%", "<1%" for a sliver, never "0%" for something that is set. */
export function formatShare(share: number): string {
    if (share > 0 && share < 0.01) {
        return '<1%'
    }
    return `${Math.round(share * 100)}%`
}

/** A count in a few characters: 950, 1.2k, 34k, 1.2M. */
export function formatCount(count: number): string {
    if (count < 1000) {
        return String(count)
    }
    const [value, unit] = count < 1_000_000 ? [count / 1000, 'k'] : [count / 1_000_000, 'M']
    return `${value < 10 ? value.toFixed(1).replace(/\.0$/, '') : Math.round(value)}${unit}`
}
