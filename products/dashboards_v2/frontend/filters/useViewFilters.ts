import { useCallback, useMemo, useRef, useState } from 'react'

import type { SavedFilter } from '../dashboard/document/dashboardTypes'
import type { FilterDefinition } from './filterDefinition'
import type { AppliedFilter } from './filtersContext'
import { findFilterKind, hasFilterOn } from './filterSpec'

const EMPTY_FILTERS: SavedFilter[] = []
const EMPTY_KINDS: FilterDefinition[] = []

export function viewFilterIsAvailable(
    filter: Omit<SavedFilter, 'id'>,
    saved: SavedFilter[],
    kinds: FilterDefinition[]
): boolean {
    const kind = findFilterKind(kinds, filter.type)
    return (
        !!kind &&
        kind.configSchema.safeParse(filter.config).success &&
        !hasFilterOn(
            saved.filter(
                (existing) => existing.type === filter.type && kind.configSchema.safeParse(existing.config).success
            ),
            filter,
            kinds
        )
    )
}

/** A view filter lives only in this mounted dashboard. Neither its definition nor its picks enter the saved
 * document or the URL. Existing dashboard filters, including locks, always take precedence. */
export function useViewFilters(
    saved: SavedFilter[] | undefined,
    kinds: FilterDefinition[] | undefined,
    allowed: readonly string[] | undefined
): {
    kinds: FilterDefinition[]
    definitions: SavedFilter[]
    values: Record<string, AppliedFilter>
    applied: AppliedFilter[]
    add: (filter: Omit<SavedFilter, 'id'>) => string | undefined
    remove: (id: string) => void
    clear: () => void
    change: (filter: SavedFilter, value: unknown) => void
} {
    const availableKinds = useMemo(
        () => kinds?.filter((kind) => allowed?.includes(kind.type)) ?? EMPTY_KINDS,
        [kinds, allowed]
    )
    const dashboardFilters = saved ?? EMPTY_FILTERS
    const [definitions, setDefinitions] = useState<SavedFilter[]>(EMPTY_FILTERS)
    const [values, setValues] = useState<Record<string, AppliedFilter>>({})
    const nextId = useRef(0)
    const available = useMemo(
        () => definitions.filter((filter) => viewFilterIsAvailable(filter, dashboardFilters, availableKinds)),
        [definitions, dashboardFilters, availableKinds]
    )
    // Keep an incomplete new chip out of the query dependency chain until it has a value.
    const applied = useMemo(
        () => Object.values(values).filter((filter) => viewFilterIsAvailable(filter, dashboardFilters, availableKinds)),
        [values, dashboardFilters, availableKinds]
    )
    const remove = useCallback((id: string) => {
        setDefinitions((current) => current.filter((filter) => filter.id !== id))
        setValues((current) => {
            if (!Object.hasOwn(current, id)) {
                return current
            }
            const { [id]: _, ...rest } = current
            return rest
        })
    }, [])
    const clear = useCallback(() => {
        setDefinitions(EMPTY_FILTERS)
        setValues((current) => (Object.keys(current).length ? {} : current))
    }, [])
    const change = useCallback(
        (filter: SavedFilter, value: unknown) => {
            const kind = findFilterKind(availableKinds, filter.type)
            const parsed = kind?.valueSchema.safeParse(value)
            const { id, type, config } = filter
            setValues((current) => {
                if (parsed?.success) {
                    return { ...current, [id]: { id, type, config, value: parsed.data } }
                }
                if (!Object.hasOwn(current, id)) {
                    return current
                }
                const { [id]: _, ...rest } = current
                return rest
            })
        },
        [availableKinds]
    )
    const add = (filter: Omit<SavedFilter, 'id'>): string | undefined => {
        if (!viewFilterIsAvailable(filter, [...dashboardFilters, ...definitions], availableKinds)) {
            return undefined
        }
        let id: string
        do {
            id = `view-filter-${++nextId.current}`
        } while (dashboardFilters.some((existing) => existing.id === id))
        setDefinitions((current) => [...current, { ...filter, id }])
        const kind = findFilterKind(availableKinds, filter.type)
        const initial = kind?.defaultValue?.(kind.configSchema.parse(filter.config))
        const parsed = initial === undefined ? undefined : kind?.valueSchema.safeParse(initial)
        if (parsed?.success) {
            setValues((current) => ({
                ...current,
                [id]: { id, type: filter.type, config: filter.config, value: parsed.data },
            }))
        }
        return id
    }
    return { kinds: availableKinds, definitions: available, values, applied, add, remove, clear, change }
}
