import { useValues } from 'kea'

import { sidebarPinsLogic } from '~/layout/today/sidebar/sidebarPinsLogic'
import { isProductPane } from '~/layout/today/todayProductPanes'
import { todayRecentsLogic } from '~/layout/today/todayRecentsLogic'
import { TodayRailPane } from '~/layout/today/todayShellLogic'
import { recentItemsModel } from '~/models/recentItemsModel'

import { railPaneEntries, railPreviewItems, railRecentItems } from './todayRailPreviewItems'
import { TodayRailPreviewList } from './TodayRailPreviewList'

export function TodayRailHoverCard({ pane, onAction }: { pane: TodayRailPane; onAction: () => void }): JSX.Element {
    const { pinnedRecords, shortcutDataLoading } = useValues(sidebarPinsLogic)
    const { recents, recentsLoading } = useValues(recentItemsModel)
    const { peopleRecents, productPaneRecents, releaseRecents } = useValues(todayRecentsLogic)
    const entries = railPaneEntries(pane, {
        pinnedRecords,
        serverRecents: recents,
        releaseRecents,
        localRecents: pane === 'people' ? peopleRecents : isProductPane(pane) ? productPaneRecents[pane] : [],
    })
    const pins = railPreviewItems(entries.pins, pane)

    return (
        <TodayRailPreviewList
            pane={pane}
            pins={pins}
            recents={railRecentItems(railPreviewItems(entries.recents, pane), pins)}
            loading={shortcutDataLoading || (entries.readsServerRecents && recentsLoading)}
            onAction={onAction}
        />
    )
}
