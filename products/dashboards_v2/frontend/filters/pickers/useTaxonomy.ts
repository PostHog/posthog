import { useEffect, useMemo, useState } from 'react'

import {
    type TaxonomyLoadCache,
    type TaxonomyLoadKind,
    type TaxonomyLoadPhase,
    captureTaxonomyLoad,
} from 'lib/components/TaxonomicFilter/taxonomyLoadTiming'

import type { TaxonomyItem, TaxonomyKind, TaxonomyList } from './taxonomy'

const SEARCH_DELAY_MS = 200
/** How long a kind's list is fresh. An older one still shows at once, and a new one replaces it when it arrives. */
const FRESH_MS = 5 * 60_000

const CACHE_LIMIT = 200

type Cached = { list: TaxonomyList; at: number }
type Shared = { promise: Promise<TaxonomyList>; controller: AbortController; waiting: number }

/** Kept between openings so a second look is instant. Failures are never cached. */
const cache = new Map<string, Cached>()
const inFlight = new Map<string, Shared>()

function remember(key: string, list: TaxonomyList): void {
    // A Map iterates in insertion order, so deleting first makes this key the newest.
    cache.delete(key)
    cache.set(key, { list, at: Date.now() })
    for (const oldest of cache.keys()) {
        if (cache.size <= CACHE_LIMIT) {
            break
        }
        cache.delete(oldest)
    }
}

type Part = {
    key: string
    kind: string
    phase: TaxonomyLoadPhase
    load: (signal: AbortSignal) => Promise<TaxonomyList>
}

const TIMED_KINDS = new Set<string>(['event', 'person', 'cohort'])

function reportLoad({ kind, phase }: Part, cache: TaxonomyLoadCache, durationMs: number, list: TaxonomyList): void {
    if (!TIMED_KINDS.has(kind)) {
        return
    }
    captureTaxonomyLoad({
        picker: 'dashboards_v2',
        kind: kind as TaxonomyLoadKind,
        phase,
        cache,
        durationMs,
        resultCount: list.total ?? list.items.length,
    })
}

const SEEN = '\u0002seen'

function partsOf(namespace: string, kinds: TaxonomyKind[], search: string | typeof SEEN): (Part | null)[] {
    return kinds.map((kind) => {
        const key = `${namespace}\u0000${kind.id}\u0000${search}`
        if (search !== SEEN) {
            return {
                key,
                kind: kind.id,
                phase: search ? 'search' : 'open',
                load: (signal) => kind.load(search, signal),
            }
        }
        const { loadSeen } = kind
        return loadSeen
            ? { key, kind: kind.id, phase: 'coverage', load: (signal) => loadSeen(signal).then((items) => ({ items })) }
            : null
    })
}

/**
 * The shared request has its own signal, so one picker closing does not cancel another's answer.
 * It is cancelled when every picker waiting for it has stopped waiting, such as after the text changes.
 */
function loadShared({ key, load }: Part, signal: AbortSignal): Promise<TaxonomyList> {
    let shared = inFlight.get(key)
    if (!shared) {
        const controller = new AbortController()
        const promise = load(controller.signal)
            .then((list) => {
                remember(key, list)
                return list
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
    seen: TaxonomyItem[]
    total?: number
    loading: boolean
    seenLoading: boolean
    /** A server search for the current text is running. Local matches already show. */
    searching: boolean
    /** The text `searched` answers. The server can match loosely, so its answers for the current text all show. */
    searchedFor: string
    failed: boolean
    searchFailed: boolean
}

type Lists = { key: string; list: TaxonomyList; failed: boolean }[]

type KindList = { items: TaxonomyItem[]; total?: number; loading: boolean; failed: boolean }

const EMPTY: TaxonomyList = { items: [] }

function useKindLists(parts: (Part | null)[], enabled: boolean, attempt: number): KindList[] {
    const keysId = parts.map((part) => part?.key ?? '').join('\u0001')
    const [lists, setLists] = useState<Lists>(() =>
        parts.flatMap((part) => {
            const hit = part ? cache.get(part.key) : undefined
            return part && hit ? [{ key: part.key, list: hit.list, failed: false }] : []
        })
    )

    useEffect(() => {
        if (!enabled) {
            return
        }
        const controller = new AbortController()
        const put = (entry: Lists[number]): void =>
            setLists((previous) => [...previous.filter((list) => list.key !== entry.key).slice(-40), entry])
        parts.forEach((part) => {
            if (!part) {
                return
            }
            const { key } = part
            const startedAt = performance.now()
            const hit = cache.get(key)
            if (hit) {
                put({ key, list: hit.list, failed: false })
                const fresh = Date.now() - hit.at < FRESH_MS
                reportLoad(part, fresh ? 'hit' : 'stale', 0, hit.list)
                if (fresh) {
                    return
                }
            }
            // A stale hit already reported the list the person saw, so its refresh is not timed.
            const missed: TaxonomyLoadCache | null = hit ? null : inFlight.has(key) ? 'shared' : 'miss'
            loadShared(part, controller.signal).then(
                (list) => {
                    put({ key, list, failed: false })
                    if (missed) {
                        reportLoad(part, missed, performance.now() - startedAt, list)
                    }
                },
                () => {
                    if (!controller.signal.aborted) {
                        put({ key, list: cache.get(key)?.list ?? EMPTY, failed: true })
                    }
                }
            )
        })
        return () => controller.abort()
        // oxlint-disable-next-line react-hooks/exhaustive-deps -- keysId stands for parts, which is a new array each render
    }, [keysId, enabled, attempt])

    return useMemo(
        () =>
            parts.map((part) => {
                const entry = part && lists.find((candidate) => candidate.key === part.key)
                return {
                    items: entry?.list.items ?? [],
                    total: entry ? (entry.list.total ?? entry.list.items.length) : undefined,
                    loading: enabled && !!part && !entry,
                    failed: !!entry?.failed,
                }
            }),
        // oxlint-disable-next-line react-hooks/exhaustive-deps -- keysId stands for parts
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
    const suggested = useKindLists(partsOf(namespace, kinds, ''), true, attempt)
    const searched = useKindLists(partsOf(namespace, kinds, typed), typed !== '', attempt)
    const seen = useKindLists(partsOf(namespace, kinds, SEEN), true, attempt)
    const current = search.trim()
    // A new object on every render would make the picker rank every kind again whenever the highlight moves.
    const states = useMemo(() => {
        const out: Record<string, KindState> = {}
        kinds.forEach((kind, index) => {
            out[kind.id] = {
                suggested: suggested[index].items,
                searched: typed ? searched[index].items : [],
                seen: seen[index].items,
                total: current === '' ? suggested[index].total : typed === current ? searched[index].total : undefined,
                loading: suggested[index].loading,
                seenLoading: seen[index].loading,
                searching: current !== '' && (typed !== current || searched[index].loading),
                searchedFor: typed,
                failed: suggested[index].failed,
                searchFailed: current !== '' && typed === current && searched[index].failed,
            }
        })
        return out
    }, [kinds, suggested, searched, seen, typed, current])
    const retry = useMemo(() => () => setAttempt((count) => count + 1), [])
    return { states, retry }
}

export function clearTaxonomyCache(): void {
    cache.clear()
    inFlight.clear()
}
