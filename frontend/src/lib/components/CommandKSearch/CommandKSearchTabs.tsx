import { useActions, useValues } from 'kea'
import { useLayoutEffect, useRef } from 'react'

import { Tabs, TabsList, TabsTrigger, cn } from '@posthog/quill'

import { TODAY_PANES } from '~/layout/today/todayRailItems'

import { COMMAND_K_LISTBOX_ID } from './CommandKSearchInput'
import { commandKSearchLogic } from './commandKSearchLogic'
import { ALL_TAB, CommandKTab, tabLabel } from './commandKTabs'

export const tabDomId = (tab: CommandKTab): string => `command-k-tab-${tab}`

/**
 * One tab per rail pane under the input. Focus stays in the input, so the tabs switch with ← and → from the edges
 * of the text, or with a click that does not take focus.
 */
export function CommandKSearchTabs(): JSX.Element | null {
    const { tabs, hasTabs, activeTab, tabItemCounts } = useValues(commandKSearchLogic)
    const { setActiveTab } = useActions(commandKSearchLogic)
    const listRef = useRef<HTMLDivElement>(null)

    // The strip scrolls sideways at narrow widths, so keep the active tab in view as the arrows move it.
    useLayoutEffect(() => {
        const list = listRef.current
        const tab = list?.querySelector<HTMLElement>(`#${tabDomId(activeTab)}`)
        if (!list || !tab) {
            return
        }
        const left = tab.offsetLeft - 8
        const right = tab.offsetLeft + tab.offsetWidth + 8
        if (left < list.scrollLeft) {
            list.scrollLeft = left
        } else if (right > list.scrollLeft + list.clientWidth) {
            list.scrollLeft = right - list.clientWidth
        }
    }, [activeTab])

    if (!hasTabs) {
        return null
    }

    return (
        <Tabs
            value={activeTab}
            onValueChange={(tab) => setActiveTab(tab as CommandKTab, 'click')}
            className="min-w-0"
            data-attr="command-k-tabs"
        >
            <div ref={listRef} className="overflow-x-auto px-2 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
                <TabsList variant="line" aria-label="Search in" aria-controls={COMMAND_K_LISTBOX_ID}>
                    {tabs.map((tab) => {
                        const count = tabItemCounts?.[tab]
                        const empty = tabItemCounts !== null && !count
                        return (
                            <TabsTrigger
                                key={tab}
                                value={tab}
                                id={tabDomId(tab)}
                                tabIndex={-1}
                                data-attr={`command-k-tab-${tab}`}
                                className={cn('shrink-0', empty && activeTab !== tab && 'opacity-50')}
                                // Keep focus in the input so typing continues after a click.
                                onMouseDown={(event: React.MouseEvent) => event.preventDefault()}
                            >
                                {tab !== ALL_TAB && (
                                    <span className="flex size-3.5 shrink-0 items-center [&_svg]:size-3.5" aria-hidden>
                                        {TODAY_PANES[tab].icon}
                                    </span>
                                )}
                                {tabLabel(tab)}
                                {count ? (
                                    <span className="text-xxs text-muted-foreground tabular-nums" translate="no">
                                        {count > 99 ? '99+' : count}
                                    </span>
                                ) : null}
                            </TabsTrigger>
                        )
                    })}
                </TabsList>
            </div>
        </Tabs>
    )
}
