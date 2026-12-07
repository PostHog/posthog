export interface FacetValueOption {
    value: string
    label: string
}

export interface FacetDefinition {
    key: string
    label: string
    aliases?: readonly string[]
    /** Values the bar suggests. With `strict`, any other value is dropped. */
    values?: readonly FacetValueOption[]
    strict?: boolean
    /** Whether `-key:value` excludes. Without it the bar never offers `-` and drops excluded filters. */
    negatable?: boolean
    /** Whether the facet holds one value, so a new filter replaces the old one. */
    single?: boolean
}

export interface FacetFilter {
    key: string
    value: string
    negated: boolean
}

export interface FacetQuery {
    filters: FacetFilter[]
    text: string
}

export type FacetSuggestion =
    | { kind: 'key'; key: string; label: string; negated: boolean }
    | { kind: 'value'; key: string; value: string; label: string; negated: boolean }

export const MAX_FACET_FILTERS = 20
export const MAX_FILTER_VALUE_LENGTH = 255
const MAX_SUGGESTIONS = 8

interface Token {
    raw: string
    negated: boolean
    key: string | null
    value: string
}

/** Splits on spaces outside double quotes, so `tag:"big launch"` stays one token. A quoted value escapes `"` and `\` with a backslash. */
function tokenize(input: string): Token[] {
    const tokens: Token[] = []
    const pattern = /(-?)(?:([A-Za-z_]+):)?(?:"((?:[^"\\]|\\.)*)"?|(\S*))/g
    let match: RegExpExecArray | null
    while ((match = pattern.exec(input)) !== null) {
        if (match[0] === '') {
            pattern.lastIndex += 1
            continue
        }
        const [raw, dash, key, quoted, plain] = match
        const value = quoted === undefined ? (plain ?? '') : quoted.replace(/\\(.)/g, '$1')
        tokens.push({ raw, negated: dash === '-', key: key ?? null, value })
    }
    return tokens
}

function findFacet(facets: readonly FacetDefinition[], key: string): FacetDefinition | undefined {
    const lowered = key.toLowerCase()
    return facets.find((facet) => facet.key === lowered || facet.aliases?.includes(lowered))
}

// The server counts characters as Python's `len` does, so an emoji counts once, not as two UTF-16 units.
function isOversized(value: string): boolean {
    return Array.from(value).length > MAX_FILTER_VALUE_LENGTH
}

function resolveValue(facet: FacetDefinition, value: string): string | null {
    const trimmed = value.trim()
    if (!trimmed || isOversized(trimmed)) {
        return null
    }
    const option = facet.values?.find(
        (candidate) =>
            candidate.value.toLowerCase() === trimmed.toLowerCase() ||
            candidate.label.toLowerCase() === trimmed.toLowerCase()
    )
    if (option) {
        return option.value
    }
    return facet.strict ? null : trimmed
}

export function addFacetFilter(
    filters: readonly FacetFilter[],
    filter: FacetFilter,
    facets: readonly FacetDefinition[]
): FacetFilter[] {
    const facet = findFacet(facets, filter.key)
    if (!facet || (filter.negated && !facet.negatable)) {
        return [...filters]
    }
    const kept = filters.filter(
        (existing) =>
            existing.key !== filter.key ||
            (!facet.single && (existing.value !== filter.value || existing.negated !== filter.negated))
    )
    return [...kept, filter].slice(-MAX_FACET_FILTERS)
}

/** Reads a typed query. Unknown keys stay as text, and a key without a value is still being typed, so it is left out. */
export function parseFacetQuery(input: string, facets: readonly FacetDefinition[]): FacetQuery {
    let filters: FacetFilter[] = []
    const words: string[] = []
    for (const token of tokenize(input)) {
        const facet = token.key ? findFacet(facets, token.key) : undefined
        if (!facet) {
            const word = token.key ? token.raw : token.value
            if (word && word !== '-') {
                words.push(token.key ? word : token.negated ? `-${word}` : word)
            }
            continue
        }
        const value = resolveValue(facet, token.value)
        if (value !== null) {
            filters = addFacetFilter(filters, { key: facet.key, value, negated: token.negated }, facets)
        }
    }
    return { filters, text: words.join(' ').trim() }
}

function quote(value: string): string {
    return /[\s"\\]/.test(value) || value === '' ? `"${value.replace(/["\\]/g, '\\$&')}"` : value
}

export function serializeFacetFilter(filter: FacetFilter): string {
    return `${filter.negated ? '-' : ''}${filter.key}:${quote(filter.value)}`
}

export function serializeFacetQuery(query: FacetQuery): string {
    return [...query.filters.map(serializeFacetFilter), query.text.trim()].filter(Boolean).join(' ')
}

/** The `filter` list the messaging overview endpoint takes, one `key:value` or `-key:value` per filter. */
export function facetFiltersToParam(filters: readonly FacetFilter[]): string[] {
    return filters
        .slice(0, MAX_FACET_FILTERS)
        .map((filter) => `${filter.negated ? '-' : ''}${filter.key}:${filter.value}`)
}

export function facetValueLabel(facets: readonly FacetDefinition[], filter: FacetFilter): string {
    const facet = findFacet(facets, filter.key)
    return facet?.values?.find((option) => option.value === filter.value)?.label ?? filter.value
}

export function facetLabel(facets: readonly FacetDefinition[], key: string): string {
    return findFacet(facets, key)?.label ?? key
}

/**
 * Suggestions for what is being typed: facet keys while no `:` is typed, then that facet's values.
 * Values already applied are left out.
 */
export function buildFacetSuggestions(
    input: string,
    facets: readonly FacetDefinition[],
    applied: readonly FacetFilter[] = []
): FacetSuggestion[] {
    const fragment = input.trimStart()
    const negated = fragment.startsWith('-')
    const body = negated ? fragment.slice(1) : fragment
    const colon = body.indexOf(':')
    if (colon === -1) {
        const typed = body.toLowerCase()
        return facets
            .filter((facet) => !negated || facet.negatable)
            .filter(
                (facet) =>
                    facet.key.startsWith(typed) ||
                    facet.label.toLowerCase().startsWith(typed) ||
                    facet.aliases?.some((alias) => alias.startsWith(typed))
            )
            .slice(0, MAX_SUGGESTIONS)
            .map((facet) => ({ kind: 'key', key: facet.key, label: facet.label, negated }))
    }
    const facet = findFacet(facets, body.slice(0, colon))
    if (!facet || (negated && !facet.negatable)) {
        return []
    }
    const typed = body
        .slice(colon + 1)
        .replace(/^"/, '')
        .toLowerCase()
    return (facet.values ?? [])
        .filter(
            (option) =>
                !applied.some(
                    (filter) => filter.key === facet.key && filter.value === option.value && filter.negated === negated
                )
        )
        .filter((option) => option.value.toLowerCase().includes(typed) || option.label.toLowerCase().includes(typed))
        .slice(0, MAX_SUGGESTIONS)
        .map((option) => ({ kind: 'value', key: facet.key, value: option.value, label: option.label, negated }))
}

export function hasOversizedFacetValue(input: string, facets: readonly FacetDefinition[]): boolean {
    return tokenize(input).some(
        (token) => token.key !== null && findFacet(facets, token.key) !== undefined && isOversized(token.value.trim())
    )
}

export function endsInsideQuote(input: string): boolean {
    return (input.replace(/\\./g, '').match(/"/g)?.length ?? 0) % 2 === 1
}
