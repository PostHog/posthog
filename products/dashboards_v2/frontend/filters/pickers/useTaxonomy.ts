import { useEffect, useMemo, useState } from 'react'

import type { TaxonomyItem, TaxonomyKind } from './taxonomy'

const SEARCH_DELAY_MS = 200
/** How long a kind's list is fresh. An older one still shows at once, and a new one replaces it when it arrives. */
const FRESH_MS = 5 * 60_000

/** Lists kept between openings. Every search prefix adds one, so the oldest go once there are more. */
const CACHE_LIMIT = 200

type Cached = { items: TaxonomyItem[]; at: number }
type Shared = { promise: Promise<TaxonomyItem[]>; controller: AbortController; waiting: number }

/** Kept between openings so a second look is instant. Failures are never cached. */
const cache = new Map<string, Cached>()
const inFlight = new Map<string, Shared>()

function remember(key: string, items: TaxonomyItem[]): void {
    // A Map iterates in insertion order, so deleting first makes this key the newest.
    cache.delete(key)
    cache.set(key, { items, at: Date.now() })
    for (const oldest of cache.keys()) {
        if (cache.size <= CACHE_LIMIT) {
            break
        }
        cache.delete(oldest)
    }
}

function cacheKeyOf(namespace: string, kind: string, search: string): string {
    return `${namespace}\u0000${kind}\u0000${search}`
}

/**
 * The shared request has its own signal, so one picker closing does not cancel another's answer.
 * It is cancelled when every picker waiting for it has stopped waiting, such as after the text changes.
 */
function loadShared(key: string, kind: TaxonomyKind, search: string, signal: AbortSignal): Promise<TaxonomyItem[]> {
    let shared = inFlight.get(key)
    if (!shared) {
        const controller = new AbortController()
        const promise = kind
            .load(search, controller.signal)
            .then((items) => {
                remember(key, items)
                return items
            })
            .finally(() => {
                if (inFlight.get(key)?.controller === controller) {
                    inFlight.delete(key)
                }
            })
        shared = { promise, controller, waiting: 0 }
        inFlight.set(key, shared)
    }
    const current = shared
    current.waiting++
    return new Promise((resolve, reject) => {
        signal.addEventListener(
            'abort',
            () => {
                reject(signal.reason)
                current.waiting--
                if (current.waiting === 0 && inFlight.get(key) === current) {
                    inFlight.delete(key)
                    current.controller.abort()
                }
            },
            { once: true }
        )
        current.promise.then(resolve, reject)
    })
}

export type KindState = {
    suggested: TaxonomyItem[]
    searched: TaxonomyItem[]
    loading: boolean
    /** A server search for the current text is running. Local matches already show. */
    searching: boolean
    /** The text `searched` answers. The server can match loosely, so its answers for the current text all show. */
    searchedFor: string
    failed: boolean
    /** The server search for the current text failed. Local matches still show. */
    searchFailed: boolean
}

type Lists = { key: string; items: TaxonomyItem[]; failed: boolean }[]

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

    return useMemo(
        () =>
            keys.map((key) => {
                const list = lists.find((entry) => entry.key === key)
                return { items: list?.items ?? [], loading: enabled && !list, failed: !!list?.failed }
            }),
        // oxlint-disable-next-line react-hooks/exhaustive-deps -- keysId stands for keys
        [lists, keysId, enabled]
    )
}

function useDebounced<T>(value: T, delayMs: number): T {
    const [debounced, setDebounced] = useState(value)
    useEffect(() => {
        const timer = setTimeout(() => setDebounced(value), delayMs)
        return () => clearTimeout(timer)
    }, [value, delayMs])
    return debounced
}

export function useTaxonomy(
    kinds: TaxonomyKind[],
    search: string,
    namespace: string
): { states: Record<string, KindState>; retry: () => void } {
    const [attempt, setAttempt] = useState(0)
    const typed = useDebounced(search.trim(), SEARCH_DELAY_MS)
    const suggested = useKindLists(namespace, kinds, '', true, attempt)
    const searched = useKindLists(namespace, kinds, typed, typed !== '', attempt)
    const current = search.trim()
    // A new object on every render would make the picker rank every kind again whenever the highlight moves.
    const states = useMemo(() => {
        const out: Record<string, KindState> = {}
        kinds.forEach((kind, index) => {
            out[kind.id] = {
                suggested: suggested[index].items,
                searched: typed ? searched[index].items : [],
                loading: suggested[index].loading,
                searching: current !== '' && (typed !== current || searched[index].loading),
                searchedFor: typed,
                failed: suggested[index].failed,
                searchFailed: current !== '' && typed === current && searched[index].failed,
            }
        })
        return out
    }, [kinds, suggested, searched, typed, current])
    const retry = useMemo(() => () => setAttempt((count) => count + 1), [])
    return { states, retry }
}

export function clearTaxonomyCache(): void {
    cache.clear()
    inFlight.clear()
}
