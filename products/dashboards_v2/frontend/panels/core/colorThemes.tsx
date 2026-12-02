import { type ReactNode, createContext, useContext, useMemo, useState } from 'react'

import { ChartThemeProvider, useResolvedChartTheme } from '@posthog/quill-charts'

/** A saved palette a dashboard or a tile can draw its charts with. The host supplies the list. */
export type ColorTheme = { id: number | string; name: string; colors: readonly string[] }

/**
 * The palette slot each series key was given. Every chart under one provider shares it, so a key such as `Chrome` gets
 * the same slot, and so the same color, in each chart that draws it, even when the charts use different themes.
 */
export const SeriesSlotsContext = createContext<Map<string, number> | null>(null)

/** The themes a dashboard and its tiles can pick from. Empty means the host offers none, so no theme is applied. */
export const ColorThemesContext = createContext<ColorTheme[]>([])

/**
 * Draws the charts inside with the colors of the theme saved as `themeId`. Without one, or when the host does not
 * offer it, they keep the theme from above.
 */
export function ColorThemeScope({
    themeId,
    children,
}: {
    themeId?: number | string
    children: ReactNode
}): JSX.Element {
    const themes = useContext(ColorThemesContext)
    const outer = useResolvedChartTheme()
    const colors = themeId === undefined ? undefined : themes.find((theme) => theme.id === themeId)?.colors
    const scoped = useMemo(() => (colors?.length ? { ...outer, colors: [...colors] } : outer), [outer, colors])
    // Always the provider, so picking a theme never changes the tree and remounts everything inside.
    return <ChartThemeProvider value={scoped}>{children}</ChartThemeProvider>
}

const NO_THEMES: ColorTheme[] = []

/**
 * Gives everything inside the themes to pick from, the dashboard's theme, and one map of series slots, so a series key
 * gets the same color in every chart on the dashboard.
 */
export function DashboardColors({
    themes = NO_THEMES,
    themeId,
    children,
}: {
    themes?: ColorTheme[]
    themeId?: number | string
    children: ReactNode
}): JSX.Element {
    const [slots] = useState(() => new Map<string, number>())
    return (
        <ColorThemesContext.Provider value={themes}>
            <SeriesSlotsContext.Provider value={slots}>
                <ColorThemeScope themeId={themeId}>{children}</ColorThemeScope>
            </SeriesSlotsContext.Provider>
        </ColorThemesContext.Provider>
    )
}
