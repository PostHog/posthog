import { useEffect, useState } from 'react'

import { loadGeography, type MapGeography } from './geography'
import type { ChoroplethGeography } from './types'

interface LoadState {
    kind: ChoroplethGeography
    geography: MapGeography | null
    error: Error | null
}

/** The parsed shapes for `kind`, or null while they load. A failed load throws, so the chart's
 *  error boundary reports it through `onError`. */
export function useMapGeography(kind: ChoroplethGeography): MapGeography | null {
    const [state, setState] = useState<LoadState>({ kind, geography: null, error: null })

    useEffect(() => {
        let cancelled = false
        loadGeography(kind).then(
            (geography) => !cancelled && setState({ kind, geography, error: null }),
            (error: unknown) =>
                !cancelled &&
                setState({ kind, geography: null, error: error instanceof Error ? error : new Error(String(error)) })
        )
        return () => {
            cancelled = true
        }
    }, [kind])

    if (state.kind !== kind) {
        return null
    }
    if (state.error) {
        throw state.error
    }
    return state.geography
}
