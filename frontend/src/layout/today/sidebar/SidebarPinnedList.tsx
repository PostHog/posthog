import { useActions, useValues } from 'kea'

import { pinnedPage, sidebarPinnedPageLogic } from './sidebarPinnedPageLogic'
import { pinShortcutId, sidebarPinsLogic } from './sidebarPinsLogic'
import { SidebarRowEnter } from './SidebarRowEnter'
import { SidebarShowMoreRow } from './SidebarShowMoreRow'
import { SortableSidebarList } from './SortableSidebarList'

export function SidebarPinnedList<T extends { key: string; type?: string; ref?: string }>({
    pane,
    pins,
    searching,
    renderPin,
    reorderable = true,
}: {
    pane: string
    pins: T[]
    searching: boolean
    renderPin: (pin: T) => JSX.Element
    reorderable?: boolean
}): JSX.Element {
    const { shownCount } = useValues(sidebarPinnedPageLogic)
    const { showMorePinned } = useActions(sidebarPinnedPageLogic)
    const { pinnedShortcutIds } = useValues(sidebarPinsLogic)
    const { movePinned } = useActions(sidebarPinsLogic)
    const { shown, hiddenCount } = pinnedPage(pins, shownCount(pane), searching)

    const rows = shown.map((pin) => ({ value: pin.key, pin }))
    const renderRow = ({ pin }: { pin: T }): JSX.Element => (
        <SidebarRowEnter key={pin.key} pinKey={pin.key}>
            {renderPin(pin)}
        </SidebarRowEnter>
    )
    const reorder = (fromIndex: number, toIndex: number): void => {
        const shortcutId = pinShortcutId(shown[fromIndex], pinnedShortcutIds)
        const overShortcutId = pinShortcutId(shown[toIndex], pinnedShortcutIds)
        if (shortcutId && overShortcutId) {
            movePinned(shortcutId, overShortcutId)
        }
    }

    return (
        <>
            {/* A filtered list has no clear place for a drop in the full order. */}
            {reorderable && !searching && rows.length > 1 ? (
                <SortableSidebarList rows={rows} renderRow={renderRow} onReorder={reorder} />
            ) : (
                rows.map(renderRow)
            )}
            {hiddenCount > 0 && (
                <SidebarShowMoreRow
                    onClick={() => showMorePinned(pane)}
                    hiddenCount={hiddenCount}
                    // pinned: autocapture data-attr, such as `home-sidebar-pinned-more`.
                    dataAttr={`${pane}-sidebar-pinned-more`}
                />
            )}
        </>
    )
}
