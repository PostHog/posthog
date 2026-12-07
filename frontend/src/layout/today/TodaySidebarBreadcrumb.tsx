import { useActions, useValues } from 'kea'

import { Button, Kbd, Tooltip, TooltipContent, TooltipTrigger, cn } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { IconShowSidebar, TODAY_PANES, todaySidebarShortcutLabel } from './todayRailItems'
import { todayShellLogic } from './todayShellLogic'
import { HIDE_SIDEBAR_ATTR, SHOW_SIDEBAR_ATTR, focusSidebarToggleAfterRender } from './todaySidebarFocus'

/** The hidden sidebar's pane title as a button that opens the sidebar again. `QuillSceneTrail` decides when it shows. */
export function TodaySidebarBreadcrumb(): JSX.Element {
    const { activePane, drawerLayout, sidebarPeeking } = useValues(todayShellLogic)
    const { toggleSidebar, requestSidebarPeek } = useActions(todayShellLogic)
    const { title } = TODAY_PANES[activePane]
    const consistentHeader = !!useFeatureFlag('CONSISTENT_SCENE_HEADER')
    // A drawer opens over the page, so it has nothing to peek.
    const peeks = consistentHeader && !drawerLayout

    return (
        <Tooltip disableHoverablePopup>
            <TooltipTrigger
                delay={0}
                render={
                    <Button
                        className="-ms-2 shrink-0 text-muted-foreground"
                        aria-label={`Show ${title} sidebar`}
                        data-attr={SHOW_SIDEBAR_ATTR}
                        onClick={() => {
                            toggleSidebar('scene_breadcrumb')
                            // A drawer moves focus into itself, so only the docked sidebar needs this.
                            if (consistentHeader && !drawerLayout) {
                                focusSidebarToggleAfterRender(HIDE_SIDEBAR_ATTR)
                            }
                        }}
                        // A mouse only: touch has no hover, and a pen tap should open the sidebar, not preview it.
                        onPointerEnter={
                            peeks ? (event) => event.pointerType === 'mouse' && requestSidebarPeek(true) : undefined
                        }
                        onPointerLeave={
                            peeks ? (event) => event.pointerType === 'mouse' && requestSidebarPeek(false) : undefined
                        }
                    />
                }
            >
                {/* The hide button centers this icon 7.5px from its edge. This button pads it by 8px, so pull it back. */}
                <IconShowSidebar className="-ms-[0.5px]" />
                {/* A narrow scene keeps only the icon, so the scene's own name has room. The label stays for screen readers. */}
                <span className={consistentHeader ? 'in-data-fold-crumbs:sr-only' : '@max-xl/main-content:hidden'}>
                    {title}
                </span>
            </TooltipTrigger>
            {/* The peek already shows what the button opens, so the tooltip steps aside for it. */}
            <TooltipContent className={cn(peeks && sidebarPeeking && 'hidden')}>
                Show sidebar
                <Kbd>{todaySidebarShortcutLabel()}</Kbd>
            </TooltipContent>
        </Tooltip>
    )
}
