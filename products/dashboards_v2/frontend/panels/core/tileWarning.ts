import { createContext, useContext, useEffect } from 'react'

/** A heading and one line per problem, such as each query of a chart that failed. */
export interface TileWarning {
    title: string
    items: { label: string; detail: string }[]
}

/** The tile a panel sits in listens here. A panel rendered on its own has no tile, so nothing listens. */
export const TileWarningContext = createContext<((warning: TileWarning | null) => void) | null>(null)

/**
 * Shows a warning icon next to the tile's title, such as when some of a chart's queries failed, so the content keeps
 * its space. Returns false when no tile listens, so the panel shows the warning itself.
 */
export function useTileWarning(warning: TileWarning | null): boolean {
    const setWarning = useContext(TileWarningContext)
    useEffect(() => {
        if (!setWarning) {
            return
        }
        setWarning(warning)
        return () => setWarning(null)
    }, [setWarning, warning])
    return setWarning !== null
}
