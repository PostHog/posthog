import { type TabHeaderSlot, type TabKey, useTabHeader } from './tabHeaderStore'

interface TabHeaderPublisherProps {
    scrollToTop?: () => void
    filter?: TabHeaderSlot['filter']
    tab: TabKey
    status: string | null
    hint?: string | null
    refreshing?: boolean
}

/**
 * Publishes the heading and controls state for a tab. Its own component, so the same screen pushed above the tabs
 * never writes the tab's header slot, and never clears it when it closes.
 */
export function TabHeaderPublisher({
    tab,
    scrollToTop,
    status,
    hint = null,
    refreshing = false,
    filter = null,
}: TabHeaderPublisherProps): null {
    useTabHeader(tab, {
        scrollToTop,
        refreshing,
        hint,
        status,
        editing: null,
        editPins: null,
        filter,
    })
    return null
}
