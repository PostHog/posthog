import { useActions, useValues } from 'kea'

import { Button, Kbd, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { IconShowSidebar, TODAY_PANES, todaySidebarShortcutLabel } from './todayRailItems'
import { todayShellLogic } from './todayShellLogic'
import { HIDE_SIDEBAR_ATTR, SHOW_SIDEBAR_ATTR, focusSidebarToggleAfterRender } from './todaySidebarFocus'

/** The hidden sidebar's pane title as a button that opens the sidebar again. `SceneHeaderTrail` places it first. */
export function TodaySidebarBreadcrumb(): JSX.Element {
    const { activePane, drawerLayout } = useValues(todayShellLogic)
    const { toggleSidebar } = useActions(todayShellLogic)
    const { title } = TODAY_PANES[activePane]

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
                            if (!drawerLayout) {
                                focusSidebarToggleAfterRender(HIDE_SIDEBAR_ATTR)
                            }
                        }}
                    />
                }
            >
                {/* The hide button centers this icon 7.5px from its edge. This button pads it by 8px, so pull it back. */}
                <IconShowSidebar className="-ms-[0.5px]" />
                {/* The scene header shows crumbs as icons below 896px of scene, so the scene's own name has room. */}
                <span className="@max-4xl/main-content:hidden">{title}</span>
            </TooltipTrigger>
            <TooltipContent>
                Show sidebar
                <Kbd>{todaySidebarShortcutLabel()}</Kbd>
            </TooltipContent>
        </Tooltip>
    )
}
