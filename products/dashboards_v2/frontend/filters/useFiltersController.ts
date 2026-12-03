import { useCallback, useMemo, useState } from 'react'

import type { FilterDefinition } from './filterDefinition'
import { withFilterValue } from './filtersContext'

export type FiltersController = {
    kinds: FilterDefinition[]
    values: Record<string, unknown>
    onValueChange: (id: string, value: unknown) => void
}

/**
 * Keeps each viewer's picked values in component state, for a host with nowhere else to keep them. A host that keeps
 * them in the URL or its own logic builds a `FiltersController` itself instead.
 */
export function useFiltersController(kinds: FilterDefinition[]): FiltersController {
    const [values, setValues] = useState<Record<string, unknown>>({})
    const onValueChange = useCallback((id: string, value: unknown) => {
        setValues((state) => withFilterValue(state, id, value))
    }, [])
    return useMemo(() => ({ kinds, values, onValueChange }), [kinds, values, onValueChange])
}
