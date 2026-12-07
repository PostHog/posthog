// pinned: data-attr values. Autocapture dashboards and Playwright selectors read them.
export const SHOW_SIDEBAR_ATTR = 'today-scene-show-sidebar'
export const HIDE_SIDEBAR_ATTR = 'today-pane-hide-sidebar'

/**
 * Showing or hiding the sidebar unmounts the button that did it: the scene's sidebar crumb, or the pane's hide button.
 * This hands focus to the button that takes its place, so keyboard users do not fall back to the start of the page.
 * It waits two frames, because the new button only renders once the open state has reached the layout.
 */
export function focusSidebarToggleAfterRender(attr: string): void {
    requestAnimationFrame(() =>
        requestAnimationFrame(() => document.querySelector<HTMLElement>(`[data-attr="${attr}"]`)?.focus())
    )
}
