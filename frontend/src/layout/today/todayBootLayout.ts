import { getAppContext } from 'lib/utils/getAppContext'

import { TODAY_DRAWER_MAX_WIDTH, TODAY_PHONE_MAX_WIDTH } from './todayShellSizes'

export interface TodayBootLayout {
    /** Rail tiles that fit in the pane list, without the foot tile, More and the account menu. */
    railTiles: number
    footTile: boolean
    sidebarWidth: number
}

// pinned: localStorage key. Renaming it shows the spinner again to everyone until their next visit.
const STORAGE_KEY = 'today-boot-layout'

export const TODAY_BOOT_LAYOUT_DEFAULT: TodayBootLayout = { railTiles: 3, footTile: true, sidebarWidth: 0 }

export function readTodayBootLayout(): TodayBootLayout | null {
    try {
        const stored = window.localStorage.getItem(STORAGE_KEY)
        const parsed = stored ? JSON.parse(stored) : null
        if (parsed && typeof parsed.railTiles === 'number' && typeof parsed.sidebarWidth === 'number') {
            return { railTiles: parsed.railTiles, footTile: !!parsed.footTile, sidebarWidth: parsed.sidebarWidth }
        }
    } catch {
        // Storage can be blocked or hold a value from another version. The boot then shows the spinner.
    }
    return null
}

export function writeTodayBootLayout(layout: TodayBootLayout | null): void {
    try {
        if (layout) {
            window.localStorage.setItem(STORAGE_KEY, JSON.stringify(layout))
        } else {
            window.localStorage.removeItem(STORAGE_KEY)
        }
    } catch {}
}

export function todaySkeletonLayoutForWindow(layout: TodayBootLayout): TodayBootLayout | null {
    if (window.innerWidth < TODAY_PHONE_MAX_WIDTH) {
        return null
    }
    return window.innerWidth < TODAY_DRAWER_MAX_WIDTH ? { ...layout, sidebarWidth: 0 } : layout
}

export function todayBootSkeletonLayout(): TodayBootLayout | null {
    const layout = readTodayBootLayout()
    return layout && isLoggedInPage() ? todaySkeletonLayoutForWindow(layout) : null
}

/** A deferred page is only ever served to a logged-in person, and its user data has not arrived yet. */
function isLoggedInPage(): boolean {
    const context = getAppContext()
    return !!context?.deferred || !!context?.current_user
}

/** themeLogic sets the body's theme once the app mounts. Before that, the server's boot theme says which to draw. */
export function bootThemeAttribute(): 'dark' | 'light' | undefined {
    if (document.body.hasAttribute('theme')) {
        return undefined
    }
    const bootTheme = document.documentElement.dataset.bootTheme
    const dark =
        bootTheme === 'dark' || (bootTheme === 'system' && window.matchMedia?.('(prefers-color-scheme: dark)').matches)
    return dark ? 'dark' : 'light'
}
