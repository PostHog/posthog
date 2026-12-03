import { useCallback, useMemo, useState } from 'react'

import type { FilterDefinition } from './filterDefinition'
import { withFilterValue } from './filtersContext'
import type { FilterPreset } from './presets/filterPresets'

export type FiltersController = {
    kinds: FilterDefinition[]
    values: Record<string, unknown>
    onValueChange: (id: string, value: unknown) => void
    /** The presets the filter bar offers. Left out, it offers none. */
    presets?: FilterPreset[]
}

/**
 * Keeps each viewer's picked values in component state, for a host with nowhere else to keep them. A host that keeps
 * them in the URL or its own logic builds a `FiltersController` itself instead.
 */
export function useFiltersController(kinds: FilterDefinition[], presets?: FilterPreset[]): FiltersController {
    const [values, setValues] = useState<Record<string, unknown>>({})
    const onValueChange = useCallback((id: string, value: unknown) => {
        setValues((state) => withFilterValue(state, id, value))
    }, [])
    return useMemo(() => ({ kinds, values, onValueChange, presets }), [kinds, values, onValueChange, presets])
}
