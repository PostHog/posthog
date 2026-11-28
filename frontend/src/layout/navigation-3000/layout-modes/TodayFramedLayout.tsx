// The grid loads with the layout, not with the lazy shell: without it the content fills the window, then jumps.
import '~/layout/today/TodayShell.scss'

import { useValues } from 'kea'
import { CSSProperties, ReactNode, Suspense, useMemo, useState } from 'react'

import { cn } from 'lib/utils/css-classes'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { SceneConfig } from 'scenes/sceneTypes'

import { navigationLogic } from '../../navigation/navigationLogic'
import { panelLayoutLogic } from '../../panel-layout/panelLayoutLogic'
import { SceneLoadingFallbackContext } from '../../scenes/sceneLoadingFallbackContext'
import { TodayRailSkeleton } from '../../today/skeleton/TodayRailSkeleton'
import { TodaySceneSkeleton } from '../../today/skeleton/TodaySceneSkeleton'
import { TodaySidebarSkeleton } from '../../today/skeleton/TodaySidebarSkeleton'
import { TodayTopBarSkeleton } from '../../today/skeleton/TodayTopBarSkeleton'
import { TODAY_BOOT_LAYOUT_DEFAULT, readTodayBootLayout } from '../../today/todayBootLayout'
import { todayShellLogic } from '../../today/todayShellLogic'
import { TODAY_RAIL_WIDTH } from '../../today/todayShellSizes'
import { FullLayoutFrame } from '../components/FullLayoutFrame'
import { MainContentColumn } from '../components/MainContentColumn'

// Load the Today UI only behind the flag, so quill does not load on every page.
const TodayContextPanelFloating = lazyWithRetry(() =>
    import('~/layout/today/TodayContextPanelFloating').then((m) => ({ default: m.TodayContextPanelFloating }))
)
const TodayShell = lazyWithRetry(() => import('~/layout/today/TodayShell').then((m) => ({ default: m.TodayShell })))
const TodaySidePanel = lazyWithRetry(() =>
    import('~/layout/today/TodaySidePanel').then((m) => ({ default: m.TodaySidePanel }))
)
const TodayTopBar = lazyWithRetry(() => import('~/layout/today/TodayTopBar').then((m) => ({ default: m.TodayTopBar })))

export function TodayFramedLayout({
    children,
    sceneConfig,
}: {
    children: ReactNode
    sceneConfig: SceneConfig | null
}): JSX.Element {
    const { mobileLayout } = useValues(navigationLogic)
    const { isLayoutNavCollapsed, navbarWidth, sidePanelWidth } = useValues(panelLayoutLogic)
    const { leftNavWidth, onAiPage, sidebarVisible, sidebarWidth } = useValues(todayShellLogic)
    // The rail's own logic loads with the shell, so its placeholder takes the tile count from the last visit.
    const [railShape] = useState(() => readTodayBootLayout() ?? TODAY_BOOT_LAYOUT_DEFAULT)

    const drawerOpen = mobileLayout && sidebarVisible
    // The scene's config is known before its code, so the placeholder takes the real scene's header and padding.
    const sceneLayout = sceneConfig?.layout
    const sceneLoading = useMemo(
        () => (
            <TodaySceneSkeleton
                header={sceneLayout !== 'app-raw-no-header'}
                padded={sceneLayout !== 'app-raw' && sceneLayout !== 'app-raw-no-header'}
            />
        ),
        [sceneLayout]
    )

    return (
        <FullLayoutFrame
            className="TodayAppLayout scrollbar-thin scrollbar-track-transparent scrollbar-thumb-[var(--color-bg-fill-scroll-thumb)] TodayAppLayout--top-bar"
            style={
                {
                    '--scene-layout-background': 'var(--color-bg-primary)',
                    '--side-panel-width': sidePanelWidth + 'px',
                    '--project-navbar-width': !mobileLayout && !isLayoutNavCollapsed ? `${navbarWidth}px` : undefined,
                    '--today-rail-width': `${TODAY_RAIL_WIDTH}px`,
                    '--left-nav-width': `${leftNavWidth}px`,
                } as CSSProperties
            }
        >
            <Suspense fallback={<TodayTopBarSkeleton className="TodayTopBar" />}>
                <TodayTopBar />
            </Suspense>
            <Suspense
                fallback={
                    <div className="TodayShell left-nav">
                        <TodayRailSkeleton
                            className="TodayShell__rail"
                            tiles={railShape.railTiles}
                            footTile={railShape.footTile}
                        />
                        {sidebarVisible && !mobileLayout && (
                            <TodaySidebarSkeleton className="TodayShell__sidebar--framed" width={sidebarWidth} />
                        )}
                    </div>
                }
            >
                <TodayShell className="left-nav" />
            </Suspense>
            <div aria-hidden className="TodayAppLayout__shadow" />
            {/* The chrome token exists only in a quill scope, so the backdrop carries data-quill. */}
            <div data-quill aria-hidden className="TodayAppLayout__backdrop bg-[var(--chrome)]" />

            <SceneLoadingFallbackContext.Provider value={sceneLoading}>
                <MainContentColumn
                    sceneConfig={sceneConfig}
                    className={cn('TodayAppLayout__content', {
                        // A docked sidebar draws the corner and the seam.
                        'TodayAppLayout__content--corner': mobileLayout || !sidebarVisible,
                        'TodayAppLayout__content--side-panel': sidePanelWidth > 0,
                    })}
                    inert={drawerOpen}
                    // The frame uses quill's border token to match the sidebar seam.
                    frame={<div data-quill aria-hidden className="TodayAppLayout__frame" />}
                    overlay={
                        !onAiPage && (
                            <Suspense fallback={null}>
                                <TodayContextPanelFloating />
                            </Suspense>
                        )
                    }
                >
                    {children}
                </MainContentColumn>
            </SceneLoadingFallbackContext.Provider>

            <Suspense fallback={null}>
                <TodaySidePanel />
            </Suspense>
        </FullLayoutFrame>
    )
}
