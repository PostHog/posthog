import { useSortable } from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'

import { IconX } from '@posthog/icons'
import { Button, Text } from '@posthog/quill'

import { SortableDragIcon } from 'lib/lemon-ui/icons'

import { TicketSidebarWidgetKey, ticketSidebarWidget } from '../TicketSidebarWidgets/ticketSidebarLayout'

export function QuillTicketSidebarWidgetEditorRow({
    widgetKey,
    unavailableReason,
    onHide,
}: {
    widgetKey: TicketSidebarWidgetKey
    unavailableReason?: string
    onHide: () => void
}): JSX.Element {
    const { setNodeRef, attributes, listeners, transform, transition } = useSortable({ id: widgetKey })
    const { title, description } = ticketSidebarWidget(widgetKey)

    return (
        <div
            ref={setNodeRef}
            // eslint-disable-next-line react/forbid-dom-props
            style={{ transform: CSS.Transform.toString(transform), transition }}
            className="flex items-start gap-2 rounded-md border border-border bg-card p-2"
            data-attr={`ticket-sidebar-widget-row-${widgetKey}`}
        >
            <span
                {...attributes}
                {...listeners}
                aria-label={`Move ${title}`}
                className="shrink-0 cursor-grab pt-0.5 text-muted-foreground"
            >
                <SortableDragIcon />
            </span>
            <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <Text size="sm" weight="semibold" className="truncate">
                    {title}
                </Text>
                <Text size="xs" variant="muted">
                    {description}
                </Text>
                {unavailableReason ? (
                    <Text size="xs" variant="muted">
                        {unavailableReason}
                    </Text>
                ) : null}
            </div>
            <Button
                size="icon-xs"
                aria-label={`Hide ${title}`}
                tooltip={`Hide ${title}`}
                onClick={onHide}
                data-attr="ticket-sidebar-widget-hide"
            >
                <IconX />
            </Button>
        </div>
    )
}
