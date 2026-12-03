import { DndContext } from '@dnd-kit/core'
import { restrictToParentElement, restrictToVerticalAxis } from '@dnd-kit/modifiers'
import { SortableContext, verticalListSortingStrategy } from '@dnd-kit/sortable'

import { IconPlus } from '@posthog/icons'
import {
    Button,
    Dialog,
    DialogBody,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Text,
} from '@posthog/quill'

import { QuillTicketSidebarWidgetEditorRow } from '../TicketSidebarWidgetEditorRow/QuillTicketSidebarWidgetEditorRow'
import { TicketSidebarWidgetSlots, ticketSidebarWidget } from '../TicketSidebarWidgets/ticketSidebarLayout'
import { useTicketSidebarWidgetsEditor } from './useTicketSidebarWidgetsEditor'

export function QuillTicketSidebarWidgetsEditor({
    slots,
    open,
}: {
    slots: TicketSidebarWidgetSlots
    open: boolean
}): JSX.Element {
    const {
        visible,
        addable,
        draftMatchesDefault,
        onDragEnd,
        hideWidget,
        showWidget,
        cancelEditing,
        saveLayout,
        resetDraftToDefault,
    } = useTicketSidebarWidgetsEditor(slots)

    return (
        <Dialog
            open={open}
            onOpenChange={(next) => {
                if (!next) {
                    cancelEditing()
                }
            }}
        >
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Edit widgets</DialogTitle>
                    <DialogDescription>
                        Drag widgets to reorder them. A hidden widget doesn't show on any ticket.
                    </DialogDescription>
                </DialogHeader>
                <DialogBody viewportClassName="flex flex-col items-start gap-3">
                    {visible.length === 0 ? (
                        <Text size="xs" variant="muted">
                            All widgets are hidden. Add one to show it on tickets.
                        </Text>
                    ) : (
                        <DndContext onDragEnd={onDragEnd} modifiers={[restrictToVerticalAxis, restrictToParentElement]}>
                            <SortableContext items={visible} strategy={verticalListSortingStrategy}>
                                <div className="flex w-full flex-col gap-2">
                                    {visible.map((key) => (
                                        <QuillTicketSidebarWidgetEditorRow
                                            key={key}
                                            widgetKey={key}
                                            unavailableReason={
                                                slots[key]?.content ? undefined : slots[key]?.unavailableReason
                                            }
                                            onHide={() => hideWidget(key)}
                                        />
                                    ))}
                                </div>
                            </SortableContext>
                        </DndContext>
                    )}
                    <DropdownMenu>
                        <DropdownMenuTrigger
                            render={
                                <Button
                                    variant="outline"
                                    size="sm"
                                    disabledReason={addable.length === 0 ? 'All widgets are already shown' : undefined}
                                    data-attr="ticket-sidebar-widgets-add"
                                />
                            }
                        >
                            <IconPlus />
                            Add widget
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="start">
                            {addable.map((key) => (
                                <DropdownMenuItem key={key} onClick={() => showWidget(key)}>
                                    {ticketSidebarWidget(key).title}
                                </DropdownMenuItem>
                            ))}
                        </DropdownMenuContent>
                    </DropdownMenu>
                </DialogBody>
                <DialogFooter className="sm:justify-between">
                    <Button
                        size="sm"
                        onClick={resetDraftToDefault}
                        disabledReason={draftMatchesDefault ? 'This is already the default layout' : undefined}
                        data-attr="ticket-sidebar-widgets-reset"
                    >
                        Reset to default
                    </Button>
                    <div className="flex items-center gap-2">
                        <Button variant="outline" size="sm" onClick={cancelEditing}>
                            Cancel
                        </Button>
                        <Button
                            variant="primary"
                            size="sm"
                            onClick={saveLayout}
                            data-attr="ticket-sidebar-widgets-save"
                        >
                            Save
                        </Button>
                    </div>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}
