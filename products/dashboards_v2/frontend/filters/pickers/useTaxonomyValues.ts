import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import type { TaxonomyPick, TaxonomyValue, TaxonomyValuesLoader } from './taxonomy'

/** Sweeping down the list must not load every row the pointer passes. */
const WANT_DELAY_MS = 150

// Kept between opens of the picker, so a property looked at before shows its values at once.
const cache = new Map<string, TaxonomyValue[]>()

export type LoadedValues = { pick: TaxonomyPick; values: TaxonomyValue[] }

function valuesKey(namespace: string, { kind, item }: TaxonomyPick): string {
    return `${namespace}\u0000${kind}\u0000${item.key}`
}

/**
 * The top values of the rows `wanted` names, loaded one row at a time. A row that stops being wanted stops loading.
 * `valuesOf` is undefined while a row loads and null when its values failed to load.
 */
export function useTaxonomyValues(
    loadValues: TaxonomyValuesLoader | undefined,
    namespace: string,
    wanted: TaxonomyPick[]
): {
    loaded: LoadedValues[]
    valuesOf: (pick: TaxonomyPick) => TaxonomyValue[] | null | undefined
} {
    const [loaded, setLoaded] = useState<Map<string, LoadedValues>>(() => new Map())
    const [failed, setFailed] = useState<Set<string>>(() => new Set())
    const failedRef = useRef(failed)
    failedRef.current = failed
    const inFlight = useRef(new Map<string, AbortController>())
    const wantedKey = wanted.map((pick) => valuesKey(namespace, pick)).join('\n')

    useEffect(() => {
        if (!loadValues) {
            return
        }
        const keyed = wanted.map((pick) => ({ pick, key: valuesKey(namespace, pick) }))
        const keys = new Set(keyed.map(({ key }) => key))
        for (const [key, controller] of inFlight.current) {
            if (!keys.has(key)) {
                controller.abort()
                inFlight.current.delete(key)
            }
        }
        const hits = keyed.filter(({ key }) => cache.has(key))
        setLoaded((current) => {
            const fresh = hits.filter(({ key }) => !current.has(key))
            if (fresh.length === 0) {
                return current
            }
            const next = new Map(current)
            for (const { pick, key } of fresh) {
                next.set(key, { pick, values: cache.get(key) ?? [] })
            }
            return next
        })
        const timer = setTimeout(() => {
            for (const { pick, key } of keyed) {
                if (cache.has(key) || failedRef.current.has(key) || inFlight.current.has(key)) {
                    continue
                }
                const controller = new AbortController()
                inFlight.current.set(key, controller)
                loadValues(pick, controller.signal)
                    .then(
                        (values) => {
                            cache.set(key, values)
                            setLoaded((current) => new Map(current).set(key, { pick, values }))
                        },
                        () => {
                            if (!controller.signal.aborted) {
                                setFailed((current) => new Set(current).add(key))
                            }
                        }
                    )
                    .finally(() => {
                        if (inFlight.current.get(key) === controller) {
                            inFlight.current.delete(key)
                        }
                    })
            }
        }, WANT_DELAY_MS)
        return () => clearTimeout(timer)
        // oxlint-disable-next-line react-hooks/exhaustive-deps -- wantedKey stands for wanted, a new array each render
    }, [loadValues, namespace, wantedKey])

    useEffect(() => {
        const controllers = inFlight.current
        return () => {
            for (const controller of controllers.values()) {
                controller.abort()
            }
            controllers.clear()
        }
    }, [])

    const valuesOf = useCallback(
        (pick: TaxonomyPick): TaxonomyValue[] | null | undefined => {
            const key = valuesKey(namespace, pick)
            return loaded.get(key)?.values ?? (failed.has(key) ? null : undefined)
        },
        [namespace, loaded, failed]
    )
    const list = useMemo(() => [...loaded.values()], [loaded])
    return { loaded: list, valuesOf }
}
