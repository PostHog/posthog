import { type ReactNode, createContext, useContext, useMemo, useState } from 'react'

import { ChartThemeProvider, useResolvedChartTheme } from '@posthog/quill-charts'

import { type AccentColor, accentColorVar } from './accentColors'
import type { ColorThemeId } from './panelSchema'

/** A saved palette a dashboard or a tile can draw its charts with. The host supplies the list. */
export type ColorTheme = { id: ColorThemeId; name: string; colors: readonly string[] }

export type Appearance = {
    /** The themes a dashboard and its tiles can pick from. Empty means no theme menu. */
    themes: ColorTheme[]
    /** The theme picked by the nearest dashboard, section or tile. */
    themeId?: ColorThemeId
    /**
     * The palette slot each series key was given. Every chart under one dashboard shares it, so a key such as `Chrome`
     * gets the same slot, and so the same color, in each chart that draws it, even when the charts use different themes.
     */
    slots: Map<string, number> | null
}

const AppearanceContext = createContext<Appearance>({ themes: [], slots: null })

export function useAppearance(): Appearance {
    return useContext(AppearanceContext)
}

/** What a host offers: its color themes and, optionally, its own CSS for some named accent colors. */
export function AppearanceProvider({
    themes,
    accentColors,
    children,
}: {
    themes: ColorTheme[]
    accentColors?: Partial<Record<AccentColor, string>>
    children: ReactNode
}): JSX.Element {
    const outer = useAppearance()
    const value = useMemo(() => ({ ...outer, themes }), [outer, themes])
    const provided = <AppearanceContext.Provider value={value}>{children}</AppearanceContext.Provider>
    if (!accentColors) {
        return provided
    }
    const style = Object.fromEntries([
        ['display', 'contents'],
        ...Object.entries(accentColors).map(([color, css]) => [accentColorVar(color as AccentColor), css]),
    ])
    return <div style={style}>{provided}</div>
}

/**
 * Draws the charts inside with the theme saved as `themeId`. Without one, or when the host does not offer it, they
 * keep the theme from above. The outermost scope, such as a dashboard's, starts the series slots its charts share.
 */
export function AppearanceScope({ themeId, children }: { themeId?: ColorThemeId; children: ReactNode }): JSX.Element {
    const outer = useAppearance()
    // Most tiles pick no theme, so they add nothing. Picking one remounts that tile once, which is rare.
    if (themeId === undefined && outer.slots) {
        return <>{children}</>
    }
    return <ThemedScope themeId={themeId}>{children}</ThemedScope>
}

function ThemedScope({ themeId, children }: { themeId?: ColorThemeId; children: ReactNode }): JSX.Element {
    const outer = useAppearance()
    const chartTheme = useResolvedChartTheme()
    const [ownSlots] = useState(() => new Map<string, number>())
    const slots = outer.slots ?? ownSlots
    const picked = themeId ?? outer.themeId
    const colors = themeId === undefined ? undefined : outer.themes.find((theme) => theme.id === themeId)?.colors
    const value = useMemo(() => ({ ...outer, themeId: picked, slots }), [outer, picked, slots])
    const scoped = useMemo(
        () => (colors?.length ? { ...chartTheme, colors: [...colors] } : chartTheme),
        [chartTheme, colors]
    )
    return (
        <AppearanceContext.Provider value={value}>
            <ChartThemeProvider value={scoped}>{children}</ChartThemeProvider>
        </AppearanceContext.Provider>
    )
}
