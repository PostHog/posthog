import { useCallback, useMemo, useState } from 'react'

import type { FilterDefinition } from './filterDefinition'
import type { QuickRange } from './time/timeRanges'

export type TimeFilterOptions = {
    ranges?: QuickRange[]
    /** The project's timezone, which a saved time without an offset is in. Left out, it is the browser's. */
    timezone?: string
}

export type FiltersController = {
    types: FilterDefinition[]
    /** Picked values by filter id. Read the time range with `pickedTime`. */
    values: Record<string, unknown>
    onValueChange: (id: string, value: unknown) => void
    /** Offers the time range picker. Left out, the dashboard shows its saved range with no picker. */
    time?: TimeFilterOptions
}

/**
 * Keeps each viewer's picked values in component state, for a host with nowhere else to keep them. A host that keeps
 * them in the URL or its own logic builds a `FiltersController` itself instead.
 */
export function useFiltersController(types: FilterDefinition[], time?: TimeFilterOptions): FiltersController {
    const [values, setValues] = useState<Record<string, unknown>>({})
    const onValueChange = useCallback((id: string, value: unknown) => {
        setValues((state) => {
            const { [id]: _, ...rest } = state
            return value === undefined ? rest : { ...rest, [id]: value }
        })
    }, [])
    return useMemo(() => ({ types, values, onValueChange, time }), [types, values, onValueChange, time])
}
