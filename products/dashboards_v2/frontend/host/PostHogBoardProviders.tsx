import { useValues } from 'kea'
import { type ReactNode, useMemo } from 'react'

import { ChartThemeProvider } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { dataThemeLogic } from 'lib/logic/dataThemeLogic'
import { teamLogic } from 'scenes/teamLogic'

import { AppearanceProvider, type ColorTheme } from '../panels/core/appearance'
import { AnnotationsProvider } from './AnnotationsProvider'

const BUILT_IN_COLOR_THEMES: ColorTheme[] = [
    {
        id: 'ocean',
        name: 'Ocean',
        colors: ['#0b5394', '#1c8ad6', '#2bb3c0', '#5fd3a6', '#1a3a5c', '#7fb3e0', '#127a77', '#a8e6cf'],
    },
]

/**
 * PostHog's setup for a page that shows a dashboard: the app's chart theme, the project's color themes and annotations.
 * A page that needs something else composes `ChartThemeProvider`, `AppearanceProvider` and `AnnotationsProvider` itself.
 */
export function PostHogBoardProviders({ children }: { children: ReactNode }): JSX.Element {
    // The app theme adds the tooltip z-index above app overlays and the Storybook snapshot switch.
    const chartTheme = useChartTheme()
    const { themes } = useValues(dataThemeLogic)
    const { timezone } = useValues(teamLogic)
    // PostHog's own theme is what charts draw with when nothing is picked, so "Default" already stands for it.
    const colorThemes = useMemo(
        (): ColorTheme[] => [
            ...BUILT_IN_COLOR_THEMES,
            ...(themes ?? []).filter((theme) => !theme.is_global).map(({ id, name, colors }) => ({ id, name, colors })),
        ],
        [themes]
    )
    return (
        <ChartThemeProvider value={chartTheme}>
            <AppearanceProvider themes={colorThemes}>
                <AnnotationsProvider timezone={timezone}>{children}</AnnotationsProvider>
            </AppearanceProvider>
        </ChartThemeProvider>
    )
}
