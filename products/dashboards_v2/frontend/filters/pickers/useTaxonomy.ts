import { useEffect, useMemo, useState } from 'react'

import type { TaxonomyItem, TaxonomyKind } from './taxonomy'

const SEARCH_DELAY_MS = 200
/** How long a kind's list is fresh. An older one still shows at once, and a new one replaces it when it arrives. */
const FRESH_MS = 5 * 60_000

type Cached = { items: TaxonomyItem[]; at: number }

/**
 * Lists kept between openings of the picker, so a second look is instant. Keyed by the host's cache key, the kind
 * and the search. Only answers are kept, never failures.
 */
const cache = new Map<string, Cached>()
const inFlight = new Map<string, Promise<TaxonomyItem[]>>()

function cacheKeyOf(namespace: string, kind: string, search: string): string {
    return `${namespace}\u0000${kind}\u0000${search}`
}

/** Loads once per key at a time, so two pickers or a quick reopen share one request. */
function loadShared(key: string, kind: TaxonomyKind, search: string, signal: AbortSignal): Promise<TaxonomyItem[]> {
    let pending = inFlight.get(key)
    if (!pending) {
        // The shared request has its own signal: one picker closing must not cancel another's answer.
        const controller = new AbortController()
        pending = kind
            .load(search, controller.signal)
            .then((items) => {
                cache.set(key, { items, at: Date.now() })
                return items
            })
            .finally(() => inFlight.delete(key))
        inFlight.set(key, pending)
    }
    return new Promise((resolve, reject) => {
        signal.addEventListener('abort', () => reject(signal.reason), { once: true })
        pending!.then(resolve, reject)
    })
}

export type KindState = {
    /** The kind's suggestions, loaded with no search. */
    suggested: TaxonomyItem[]
    /** What the server found for the current search. Empty with no search. */
    searched: TaxonomyItem[]
    /** Nothing to show yet. */
    loading: boolean
    /** A server search for the current text is running. Local matches already show. */
    searching: boolean
    failed: boolean
}

type Lists = { key: string; items: TaxonomyItem[]; failed: boolean }[]

/** Each kind's list for `search`, in the kinds' order. Shows a cached list at once and refreshes a stale one. */
function useKindLists(
    namespace: string,
    kinds: TaxonomyKind[],
    search: string,
    enabled: boolean,
    attempt: number
): { items: TaxonomyItem[]; loading: boolean; failed: boolean }[] {
    const keys = kinds.map((kind) => cacheKeyOf(namespace, kind.id, search))
    const keysId = keys.join('\u0001')
    const [lists, setLists] = useState<Lists>(() =>
        keys.flatMap((key) => {
            const hit = cache.get(key)
            return hit ? [{ key, items: hit.items, failed: false }] : []
        })
    )

    useEffect(() => {
        if (!enabled) {
            return
        }
        const controller = new AbortController()
        const put = (entry: Lists[number]): void =>
            setLists((previous) => [...previous.filter((list) => list.key !== entry.key).slice(-40), entry])
        kinds.forEach((kind, index) => {
            const key = keys[index]
            const hit = cache.get(key)
            if (hit) {
                put({ key, items: hit.items, failed: false })
                if (Date.now() - hit.at < FRESH_MS) {
                    return
                }
            }
            loadShared(key, kind, search, controller.signal).then(
                (items) => put({ key, items, failed: false }),
                () => {
                    if (!controller.signal.aborted) {
                        put({ key, items: cache.get(key)?.items ?? [], failed: true })
                    }
                }
            )
        })
        return () => controller.abort()
        // oxlint-disable-next-line react-hooks/exhaustive-deps -- keysId stands for keys and kinds, which are new arrays each render
    }, [keysId, enabled, attempt])

    return keys.map((key) => {
        const list = lists.find((entry) => entry.key === key)
        return { items: list?.items ?? [], loading: enabled && !list, failed: !!list?.failed }
    })
}

function useDebounced<T>(value: T, delayMs: number): T {
    const [debounced, setDebounced] = useState(value)
    useEffect(() => {
        const timer = setTimeout(() => setDebounced(value), delayMs)
        return () => clearTimeout(timer)
    }, [value, delayMs])
    return debounced
}

/**
 * Every kind's suggestions, loaded together as soon as the picker opens, and a server search per kind once typing
 * pauses. The local list filters as the person types, so matches show before the server answers.
 */
export function useTaxonomy(
    kinds: TaxonomyKind[],
    search: string,
    namespace: string
): { states: Record<string, KindState>; retry: () => void } {
    const [attempt, setAttempt] = useState(0)
    const typed = useDebounced(search.trim(), SEARCH_DELAY_MS)
    const suggested = useKindLists(namespace, kinds, '', true, attempt)
    const searched = useKindLists(namespace, kinds, typed, typed !== '', attempt)
    const states: Record<string, KindState> = {}
    kinds.forEach((kind, index) => {
        states[kind.id] = {
            suggested: suggested[index].items,
            searched: typed ? searched[index].items : [],
            loading: suggested[index].loading,
            searching: search.trim() !== '' && (typed !== search.trim() || searched[index].loading),
            failed: suggested[index].failed,
        }
    })
    const retry = useMemo(() => () => setAttempt((count) => count + 1), [])
    return { states, retry }
}

/** For tests: forget every cached list. */
export function clearTaxonomyCache(): void {
    cache.clear()
    inFlight.clear()
}
