import { DragEndEvent } from '@dnd-kit/core'
import { useActions, useValues } from 'kea'

import { TicketSidebarWidgetKey, TicketSidebarWidgetSlots } from '../TicketSidebarWidgets/ticketSidebarLayout'
import { ticketSidebarWidgetsLogic } from '../TicketSidebarWidgets/ticketSidebarWidgetsLogic'

export interface TicketSidebarWidgetsEditorState {
    visible: TicketSidebarWidgetKey[]
    addable: TicketSidebarWidgetKey[]
    draftMatchesDefault: boolean
    onDragEnd: (event: DragEndEvent) => void
    hideWidget: (key: TicketSidebarWidgetKey) => void
    showWidget: (key: TicketSidebarWidgetKey) => void
    cancelEditing: () => void
    saveLayout: () => void
    resetDraftToDefault: () => void
}

/** The widget editor's lists and drag handling. Both editor views render it. */
export function useTicketSidebarWidgetsEditor(slots: TicketSidebarWidgetSlots): TicketSidebarWidgetsEditorState {
    const { layout, draftMatchesDefault } = useValues(ticketSidebarWidgetsLogic)
    const { moveWidget, hideWidget, showWidget, cancelEditing, saveLayout, resetDraftToDefault } =
        useActions(ticketSidebarWidgetsLogic)

    // A widget this user can't see, such as staff actions, keeps its place in the layout but is left out here.
    const canSee = (key: TicketSidebarWidgetKey): boolean => key in slots

    return {
        visible: layout.visible.filter(canSee),
        addable: layout.hidden.filter(canSee),
        draftMatchesDefault,
        onDragEnd: ({ active, over }) => {
            if (!over || active.id === over.id) {
                return
            }
            const fromIndex = layout.visible.indexOf(active.id as TicketSidebarWidgetKey)
            const toIndex = layout.visible.indexOf(over.id as TicketSidebarWidgetKey)
            if (fromIndex >= 0 && toIndex >= 0) {
                moveWidget(fromIndex, toIndex)
            }
        },
        hideWidget,
        showWidget,
        cancelEditing,
        saveLayout,
        resetDraftToDefault,
    }
}
