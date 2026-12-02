import { useMemo } from 'react'

import type { MenuAction } from '../../menu/menuAction'
import { showAction } from '../../tiles/menu/appearanceActions'
import { contentTilesInOrder } from '../../tiles/TileSlideshow'
import { useDashboard } from '../core/dashboardContext'
import { gridTabs } from '../document/dashboardTypes'
import { everyTile } from '../document/tileTree'
import { imageActions } from './dashboardImage'

/**
 * The dashboard's own actions, after the host's `dashboardActions`. `DashboardMenu` shows them; a host with its own menu,
 * such as a scene's menu bar, can render them there instead. Call it inside `DashboardView`, such as in its `header`.
 */
export function useDashboardActions(): MenuAction[] {
    const {
        dashboard,
        activeTab,
        panels,
        disabledReasonFor,
        onEdit,
        downloadImage,
        downloadAllTabsImage,
        copyImage,
        downloadingImage,
        dashboardActions,
        filters,
        showSlideshow,
    } = useDashboard()
    const hasFilterKinds = !!filters && filters.kinds.length > 0
    const showFilterBar = !!dashboard.showFilterBar
    // The image shows only the tab on screen, so with several tabs the menu says it is the tab.
    const severalTabs = gridTabs(dashboard).length > 1
    const downloadLabel = severalTabs ? 'Download tab as' : 'Download as'
    const copyLabel = severalTabs ? 'Copy tab as image' : 'Copy as image'
    const firstSlide = contentTilesInOrder(activeTab.tiles)[0]?.id
    return useMemo(() => {
        const actions: MenuAction[] = []
        if (firstSlide) {
            actions.push({
                key: 'slideshow',
                label: 'Slideshow',
                dataAttr: 'dashboard-v2-slideshow-open',
                group: 'view',
                disabledReason: null,
                onSelect: () => showSlideshow(firstSlide),
            })
        }
        actions.push(
            ...imageActions({
                downloadLabel,
                copyLabel,
                dataAttrPrefix: 'dashboard-v2',
                making: downloadingImage,
                download: (format) => downloadImage(format),
                copy: () => copyImage(),
                downloadAll: gridTabs(dashboard).length > 1 ? downloadAllTabsImage : undefined,
            })
        )
        const appearance = showAction(
            { key: 'tab-appearance', label: 'All tiles', dataAttr: 'dashboard-v2-tab-appearance' },
            everyTile(activeTab.tiles),
            panels,
            disabledReasonFor('setTilesAppearance'),
            onEdit
        )
        if (appearance) {
            actions.push(appearance)
        }
        if (hasFilterKinds) {
            actions.push({
                key: 'allow-filters',
                label: 'Show filter bar',
                dataAttr: 'dashboard-v2-allow-filters',
                disabledReason: disabledReasonFor('setShowFilterBar'),
                checked: showFilterBar,
                onSelect: () => onEdit({ edit: 'setShowFilterBar', shown: !showFilterBar }),
            })
        }
        return dashboardActions ? dashboardActions(actions) : actions
    }, [
        firstSlide,
        showSlideshow,
        downloadLabel,
        copyLabel,
        downloadImage,
        downloadAllTabsImage,
        copyImage,
        downloadingImage,
        dashboardActions,
        activeTab.tiles,
        panels,
        disabledReasonFor,
        onEdit,
        hasFilterKinds,
        showFilterBar,
    ])
}
