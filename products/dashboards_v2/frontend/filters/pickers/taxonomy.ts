export type TaxonomyValueType = 'String' | 'Numeric' | 'Boolean' | 'DateTime'

export type TaxonomyItem = {
    key: string
    label: string
    type?: TaxonomyValueType
    /** The share of a recent sample that has this key set, from 0 to 1. Items with a share were seen recently. */
    share?: number
    count?: number
}

export type TaxonomyList = {
    items: TaxonomyItem[]
    /** How many exist when the server sent only some of them. Left out, `items` is the whole list. */
    total?: number
}

export type TaxonomyKind = {
    id: string
    label: string
    shortLabel: string
    icon?: 'event' | 'person' | 'cohort' | 'group' | 'session'
    /** With no search, the items to suggest, most useful first. With a search, every item whose name matches. */
    load: (search: string, signal: AbortSignal) => Promise<TaxonomyList>
    /**
     * The items seen in a recent sample, each with its `share`. It loads apart from `load`,
     * so a slow sample never holds back the list.
     */
    loadSeen?: (signal: AbortSignal) => Promise<TaxonomyItem[]>
    shareOf?: string
    countUnit?: { one: string; other: string }
}

export type TaxonomyPick = { kind: string; item: TaxonomyItem }

/** Looks to compare while the design settles, not a setting a person changes. */
export type TaxonomyPickerVariant = 'sections' | 'compact' | 'split'

export type TaxonomySearch = {
    kinds: TaxonomyKind[]
    /** Read when the picker opens, so a host can switch looks without a reload. Nothing keeps the picker's own look. */
    variant?: () => TaxonomyPickerVariant | undefined
    values?: TaxonomyValuesLoader
    namespace?: () => string
}

export type TaxonomyValue = { value: string; count?: number }

export type TaxonomyValuesLoader = (pick: TaxonomyPick, signal: AbortSignal) => Promise<TaxonomyValue[]>

export const ALL_TAB_ROWS = 6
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
    recent: TaxonomyItem[]
    seen: TaxonomyItem[]
    other: TaxonomyItem[]
    flags: TaxonomyItem[]
    total: number
}

/**
 * A searched item keeps the share its suggestion had, so a match never loses its number.
 * Server answers for the current text all stay, because a server can return loose matches such as typos.
 */
export function rankKind(
    suggested: TaxonomyItem[],
    searched: TaxonomyItem[],
    search: string,
    recentKeys: string[],
    searchedFor: string = search.trim(),
    seen: TaxonomyItem[] = []
): RankedKind {
    const byKey = new Map<string, TaxonomyItem>()
    for (const item of [...seen, ...suggested, ...searched]) {
        const known = byKey.get(item.key)
        byKey.set(item.key, known ? { ...item, ...known, type: known.type ?? item.type } : item)
    }
    const answered = new Set(searchedFor === search.trim() ? searched.map((item) => item.key) : [])
    const matching = [...byKey.values()].filter((item) => answered.has(item.key) || matchesSearch(item, search))
    const searching = search.trim() !== ''
    const flags = searching ? [] : matching.filter((item) => isFeatureFlagKey(item.key))
    const listed = searching ? matching : matching.filter((item) => !isFeatureFlagKey(item.key))
    const recent = recentKeys.flatMap((key) => listed.filter((item) => item.key === key))
    const rest = listed.filter((item) => !recentKeys.includes(item.key))
    const measured = rest
        .filter((item) => item.share !== undefined || item.count !== undefined)
        .sort((a, b) => (b.share ?? 0) - (a.share ?? 0) || (b.count ?? 0) - (a.count ?? 0))
    const other = rest.filter((item) => item.share === undefined && item.count === undefined)
    return { recent, seen: measured, other, flags, total: matching.length }
}

/** A share as a short percentage: "84%", "<1%" for a sliver, never "0%" for something that is set. */
export function formatShare(share: number): string {
    if (share > 0 && share < 0.01) {
        return '<1%'
    }
    return `${Math.round(share * 100)}%`
}

export function countUnitFor(unit: { one: string; other: string }, count: number): string {
    return count === 1 ? unit.one : unit.other
}

export function formatCount(count: number): string {
    if (count < 1000) {
        return String(count)
    }
    const [value, unit] = count < 1_000_000 ? [count / 1000, 'k'] : [count / 1_000_000, 'M']
    return `${value < 10 ? value.toFixed(1).replace(/\.0$/, '') : Math.round(value)}${unit}`
}
