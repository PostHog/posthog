import { useActions, useValues } from 'kea'
import { Fragment } from 'react'

import { IconPencil } from '@posthog/icons'
import { Button, Text } from '@posthog/quill'

import { QuillTicketSidebarWidgetsEditor } from '../TicketSidebarWidgetsEditor/QuillTicketSidebarWidgetsEditor'
import { TicketSidebarWidgetSlots, shownTicketSidebarWidgets } from './ticketSidebarLayout'
import { ticketSidebarWidgetsLogic } from './ticketSidebarWidgetsLogic'

/** The widgets under quill. The editor opens as a dialog over them, so a long list scrolls inside it. */
export function QuillTicketSidebarWidgets({ slots }: { slots: TicketSidebarWidgetSlots }): JSX.Element {
    const { layout, isEditing } = useValues(ticketSidebarWidgetsLogic)
    const { startEditing } = useActions(ticketSidebarWidgetsLogic)
    const shown = shownTicketSidebarWidgets(layout, slots)

    return (
        <>
            <div className="flex items-center justify-between gap-2">
                <Text size="sm" weight="semibold" render={<h3 />} className="m-0">
                    Widgets
                </Text>
                <Button size="sm" onClick={startEditing} data-attr="ticket-sidebar-widgets-edit">
                    <IconPencil />
                    Edit widgets
                </Button>
            </div>
            <QuillTicketSidebarWidgetsEditor slots={slots} open={isEditing} />
            {shown.length === 0 ? (
                <Text size="xs" variant="muted">
                    No widgets to show on this ticket.
                </Text>
            ) : (
                shown.map(({ key, content }) => <Fragment key={key}>{content}</Fragment>)
            )}
        </>
    )
}
