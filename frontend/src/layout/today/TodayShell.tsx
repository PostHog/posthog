import './TodayFrame.scss'
import './TodayShell.scss'

import { useActions, useMountedLogic, useValues } from 'kea'
import { ComponentType, Suspense, useEffect, useRef } from 'react'

import 'scenes/project-homepage/today/Today.scss'
import { keyBinds } from 'lib/components/Shortcuts/shortcuts'
import { useShortcut } from 'lib/components/Shortcuts/useShortcut'
import { ResizerLogicProps, resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import { cn } from 'lib/utils/css-classes'
import { lazyWithRetry } from 'lib/utils/retryImport'

import { QuillSceneHeader } from '~/layout/scenes/components/QuillSceneHeader'

import { CHATS_PLACE, TodayPlaceIcon } from './places/todayPlaces'
import { todayPlacesLogic } from './places/todayPlacesLogic'
import { TodayPaneSkeleton } from './skeleton/TodayPaneSkeleton'
import { TodayCustomizeRailDialog } from './TodayCustomizeRailDialog'
import { TodayDesignChangelogCard } from './TodayDesignChangelogCard'
import { TodayNavSwitchDialog } from './TodayNavSwitchDialog'
import { TodayPhoneHeader } from './TodayPhoneHeader'
import { TodayPreviewCardProvider } from './TodayPreviewCardProvider'
import { TodayRail } from './TodayRail'
import { TodayRailCustomizeDemo } from './TodayRailCustomizeDemo'
import { TODAY_PANES } from './todayRailItems'
import { todayRecentsLogic } from './todayRecentsLogic'
import { TodayResizeGrip } from './TodayResizeGrip'
import {
    TODAY_SIDEBAR_CLOSE_THRESHOLD,
    TODAY_SIDEBAR_MAX_WIDTH,
    TodayRailPane,
    clampSidebarWidth,
    todayShellLogic,
} from './todayShellLogic'
import { TodaySidebarCollapseButton } from './TodaySidebarCollapseButton'
import { SHOW_SIDEBAR_ATTR, focusSidebarToggleAfterRender } from './todaySidebarFocus'
import { TodaySidebarFooter } from './TodaySidebarFooter'
import { TodaySidebarPinButton } from './TodaySidebarPinButton'
import { TodayTabBar } from './TodayTabBar'
import { TodayTour } from './TodayTour'
import { useTodayPaneTransition } from './useTodayPaneTransition'

const TodaySpacesPane = lazyWithRetry(() => import('./TodaySpacesPane').then((m) => ({ default: m.TodaySpacesPane })))
const TodayAnalyticsSidebar = lazyWithRetry(() =>
    import('products/today/frontend/analytics/TodayAnalyticsSidebar').then((m) => ({
        default: m.TodayAnalyticsSidebar,
    }))
)
const TodayProductPaneSidebar = lazyWithRetry(() =>
    import('products/today/frontend/pane/TodayProductPaneSidebar').then((m) => ({
        default: m.TodayProductPaneSidebar,
    }))
)
const TodayMonitorSidebar = (): JSX.Element => <TodayProductPaneSidebar pane="monitor" />
const TodayAutomateSidebar = (): JSX.Element => <TodayProductPaneSidebar pane="automate" />
const TodayDataSidebar = (): JSX.Element => <TodayProductPaneSidebar pane="data" />
const TodayHomeSidebar = lazyWithRetry(() =>
    import('products/today/frontend/home/TodayHomeSidebar').then((m) => ({
        default: m.TodayHomeSidebar,
    }))
)
const TodayPeopleSidebar = lazyWithRetry(() =>
    import('./TodayPeopleSidebar').then((m) => ({ default: m.TodayPeopleSidebar }))
)
const TodayProductsPane = lazyWithRetry(() =>
    import('./TodayProductsPane').then((m) => ({ default: m.TodayProductsPane }))
)
const ReleaseSidebar = lazyWithRetry(() =>
    import('products/release/frontend/ReleaseSidebar').then((m) => ({ default: m.ReleaseSidebar }))
)
const TodayPlaceSidebar = lazyWithRetry(() =>
    import('products/today/frontend/places/TodayPlaceSidebar').then((m) => ({ default: m.TodayPlaceSidebar }))
)
const TodayPlaceHeaderActions = lazyWithRetry(() =>
    import('products/today/frontend/places/TodayPlaceHeaderActions').then((m) => ({
        default: m.TodayPlaceHeaderActions,
    }))
)
const TodayPlacesAgentListener = lazyWithRetry(() =>
    import('products/today/frontend/places/TodayPlacesAgentListener').then((m) => ({
        default: m.TodayPlacesAgentListener,
    }))
)
function TodayPlaceHeaderActionsSlot(): JSX.Element {
    return (
        <Suspense fallback={null}>
            <TodayPlaceHeaderActions />
        </Suspense>
    )
}
const TodaySettingsSidebar = lazyWithRetry(() =>
    import('./TodaySettingsSidebar').then((m) => ({ default: m.TodaySettingsSidebar }))
)
const PANE_SIDEBARS: Record<TodayRailPane, { Sidebar: ComponentType; previews?: boolean }> = {
    home: { Sidebar: TodayHomeSidebar, previews: true },
    spaces: { Sidebar: TodaySpacesPane },
    analytics: { Sidebar: TodayAnalyticsSidebar, previews: true },
    monitor: { Sidebar: TodayMonitorSidebar, previews: true },
    people: { Sidebar: TodayPeopleSidebar, previews: true },
    release: { Sidebar: ReleaseSidebar, previews: true },
    automate: { Sidebar: TodayAutomateSidebar, previews: true },
    data: { Sidebar: TodayDataSidebar, previews: true },
    settings: { Sidebar: TodaySettingsSidebar },
    products: { Sidebar: TodayProductsPane },
}

function builtinPlacePane(builtin: string | undefined): TodayRailPane | null {
    const pane = builtin === CHATS_PLACE ? 'spaces' : builtin
    return pane && Object.hasOwn(PANE_SIDEBARS, pane) ? (pane as TodayRailPane) : null
}

const NewSpaceDialog = lazyWithRetry(() =>
    import('products/today/frontend/spaces/NewSpaceDialog').then((m) => ({ default: m.NewSpaceDialog }))
)

/** The left navigation under the Today layout: the rail, then the sidebar for the pane the rail has open. */
export function TodayShell({ className }: { className?: string }): JSX.Element {
    const {
        activePane,
        drawerLayout,
        paneHasSidebar,
        phoneLayout,
        sidebarVisible,
        sidebarWidth,
        sidebarDockRoom,
        phoneHeaderHidden,
        railWidth,
    } = useValues(todayShellLogic)
    const { setMobileSidebarOpen, setSidebarOpen, setSidebarWidth, toggleSidebar } = useActions(todayShellLogic)
    const { placesEnabled, legacyPane, activePlace, placeMode } = useValues(todayPlacesLogic)
    const shownPane: TodayRailPane = placesEnabled && legacyPane ? legacyPane : activePane
    const paneRef = useRef<HTMLDivElement>(null)
    useTodayPaneTransition((placeMode ? activePlace?.id : shownPane) as TodayRailPane, paneRef, {
        animatePane: sidebarVisible && !phoneLayout,
    })
    // Mounted with the shell rather than the shell logic, so its code loads with the lazy shell, not on every page.
    useMountedLogic(todayRecentsLogic)
    useShortcut({
        name: 'ToggleLeftNav',
        keybind: [keyBinds.toggleLeftNav, keyBinds.toggleLeftNavFallback],
        intent: 'Toggle collapse left navigation',
        interaction: 'function',
        callback: () => toggleSidebar('shortcut'),
        ignoreInEditable: true,
    })
    const sidebarRef = useRef<HTMLDivElement | null>(null)
    const drawerRef = useRef<HTMLElement | null>(null)
    const returnFocusRef = useRef<HTMLElement | null>(null)

    const resizerLogicProps: ResizerLogicProps = {
        // pinned: storage key for the persisted width. Renaming it resets everyone's sidebar width.
        logicKey: 'today-sidebar',
        placement: 'right',
        containerRef: sidebarRef,
        persistent: true,
        closeThreshold: TODAY_SIDEBAR_CLOSE_THRESHOLD,
        // Beside the open side panel, a drag stops where the scene would drop under its minimum. Past that the sidebar
        // would turn into a drawer under the pointer. Always set, because kea merges new props into the old.
        maxSize: Math.min(TODAY_SIDEBAR_MAX_WIDTH, sidebarDockRoom),
        onToggleClosed: (closed) => setSidebarOpen(!closed),
    }
    const { desiredSize } = useValues(resizerLogic(resizerLogicProps))

    // The app layout reads the width from the shell logic to size the main column, so copy each change there.
    useEffect(() => {
        setSidebarWidth(clampSidebarWidth(desiredSize))
    }, [desiredSize, setSidebarWidth])

    useEffect(() => {
        if (!drawerLayout) {
            return
        }
        if (sidebarVisible) {
            returnFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
            drawerRef.current?.focus()
        } else if (returnFocusRef.current) {
            if (returnFocusRef.current.isConnected && returnFocusRef.current !== document.body) {
                returnFocusRef.current.focus()
            } else {
                // The scene's sidebar crumb opened the drawer and unmounted before this effect saved it, so the page body
                // was saved instead. The crumb that replaces it takes focus.
                focusSidebarToggleAfterRender(SHOW_SIDEBAR_ATTR)
            }
            returnFocusRef.current = null
        }
    }, [drawerLayout, sidebarVisible])

    const builtinPane = placeMode ? builtinPlacePane(activePlace?.builtin) : null
    const paneSidebar = builtinPane
        ? PANE_SIDEBARS[builtinPane]
        : placeMode
          ? { Sidebar: TodayPlaceSidebar, previews: true }
          : paneHasSidebar
            ? PANE_SIDEBARS[shownPane]
            : null
    const paneContent = (
        <Suspense fallback={<TodayPaneSkeleton />}>
            {paneSidebar &&
                (paneSidebar.previews ? (
                    <TodayPreviewCardProvider disabled={phoneLayout}>
                        <paneSidebar.Sidebar />
                    </TodayPreviewCardProvider>
                ) : (
                    <paneSidebar.Sidebar />
                ))}
        </Suspense>
    )

    const { title: paneTitle, action: PaneAction } =
        placeMode && activePlace
            ? {
                  title: activePlace.name,
                  action: builtinPane ? TODAY_PANES[builtinPane].action : TodayPlaceHeaderActionsSlot,
              }
            : TODAY_PANES[shownPane]
    const pane = (
        <div ref={paneRef} className="TodayShell__pane">
            <QuillSceneHeader
                // Transparent, not removed: the scene header keeps its border inside the same height, so both headers
                // center their buttons on the same line.
                // `--today-header-height` follows the scene header's line count, so both bottom borders stay in one line.
                className="group/header h-[var(--today-header-height,2.625rem)] items-start border-b-transparent pt-1.75"
                back={
                    <TodaySidebarCollapseButton
                        icon={
                            placeMode && activePlace ? (
                                <TodayPlaceIcon icon={activePlace.icon} />
                            ) : (
                                TODAY_PANES[shownPane].icon
                            )
                        }
                    />
                }
                title={
                    // The header gap puts the title 2px to the right of the pane row labels. Pull it back so they line up.
                    <div className="-ms-0.5 flex min-w-0 items-center gap-1">
                        <h2 className="m-0 min-w-0 truncate text-base font-bold text-foreground">{paneTitle}</h2>
                        <TodaySidebarPinButton />
                    </div>
                }
                actions={
                    PaneAction && (
                        <div className="-me-2 flex items-center gap-2">
                            <PaneAction />
                        </div>
                    )
                }
            />
            {paneContent}
        </div>
    )

    const overlays = (
        <>
            {placesEnabled && (
                <Suspense fallback={null}>
                    <TodayPlacesAgentListener />
                </Suspense>
            )}
            {/* Mounted here so the sidebar and the spaces page open the same dialog. */}
            {(activePane === 'spaces' || builtinPane === 'spaces') && (
                <Suspense fallback={null}>
                    <NewSpaceDialog />
                </Suspense>
            )}
            <TodayNavSwitchDialog />
            <TodayTour />
            {/* The phone layout has no rail, so nothing here has a rail to talk about. */}
            {!phoneLayout && (
                <>
                    <TodayCustomizeRailDialog />
                    {!placesEnabled && <TodayDesignChangelogCard />}
                    {!placesEnabled && <TodayRailCustomizeDemo />}
                </>
            )}
        </>
    )

    if (phoneLayout) {
        return (
            <div data-quill className={cn('Today TodayShell TodayShell--phone', className)}>
                {!sidebarVisible && !phoneHeaderHidden && <TodayPhoneHeader />}
                <aside
                    ref={drawerRef}
                    tabIndex={-1}
                    className="group/sidebar TodayShell__sidebar TodayShell__page outline-none"
                    data-open={sidebarVisible}
                    aria-label={paneTitle}
                    aria-hidden={!sidebarVisible}
                    {...(sidebarVisible ? {} : { inert: '' })}
                >
                    {pane}
                    <TodaySidebarFooter />
                </aside>
                <TodayTabBar />
                {overlays}
            </div>
        )
    }

    return (
        <div
            data-quill
            className={cn('Today TodayShell bg-[var(--chrome)]', className)}
            // eslint-disable-next-line react/forbid-dom-props
            style={{ '--today-rail-width': `${railWidth}px` } as React.CSSProperties}
        >
            <TodayRail />
            {drawerLayout ? (
                <>
                    <div
                        className="TodayShell__scrim"
                        data-open={sidebarVisible}
                        aria-hidden
                        onClick={() => setMobileSidebarOpen(false)}
                    />
                    <aside
                        ref={drawerRef}
                        tabIndex={-1}
                        className="group/sidebar TodayShell__sidebar TodayShell__drawer outline-none"
                        data-open={sidebarVisible}
                        // Escape from inside the drawer. A handler between it and the window stops the key, so the
                        // logic's window listener only hears it while focus is outside the drawer.
                        onKeyDown={(event) => event.key === 'Escape' && setMobileSidebarOpen(false)}
                        aria-label={paneTitle}
                        aria-hidden={!sidebarVisible}
                        {...(sidebarVisible ? {} : { inert: '' })}
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{ width: sidebarWidth }}
                    >
                        {pane}
                    </aside>
                </>
            ) : (
                sidebarVisible && (
                    <aside
                        ref={sidebarRef}
                        className="group/sidebar TodayShell__sidebar TodayShell__sidebar--framed relative bg-surface-primary"
                        data-places-drag={placesEnabled || undefined}
                        aria-label={paneTitle}
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{ width: sidebarWidth }}
                    >
                        {pane}
                        <TodayResizeGrip
                            resizerProps={resizerLogicProps}
                            tooltipSide="inline-end"
                            aria-label="Resize sidebar"
                            data-attr="today-sidebar-resize"
                            placement="end-border"
                        />
                    </aside>
                )
            )}
            {overlays}
        </div>
    )
}
