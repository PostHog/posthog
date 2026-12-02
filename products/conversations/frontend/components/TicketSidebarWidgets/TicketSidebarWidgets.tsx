import { useActions, useValues } from 'kea'
import { Fragment } from 'react'

import { IconPencil } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { QuillTicketSidebarWidgetsEditor } from '../TicketSidebarWidgetsEditor/QuillTicketSidebarWidgetsEditor'
import { TicketSidebarWidgetsEditor } from '../TicketSidebarWidgetsEditor/TicketSidebarWidgetsEditor'
import { TicketSidebarWidgetSlots } from './ticketSidebarLayout'
import { ticketSidebarWidgetsLogic } from './ticketSidebarWidgetsLogic'

export function TicketSidebarWidgets({ slots }: { slots: TicketSidebarWidgetSlots }): JSX.Element {
    const { layout, isEditing } = useValues(ticketSidebarWidgetsLogic)
    const { startEditing } = useActions(ticketSidebarWidgetsLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    // The quill editor is a dialog over the widgets, so a long list scrolls inside it.
    if (isEditing && !todayRailNav) {
        return <TicketSidebarWidgetsEditor slots={slots} />
    }

    const shown = layout.visible.flatMap((key) => {
        const content = slots[key]?.content
        return content ? [{ key, content }] : []
    })

    return (
        <>
            <div className="flex items-center justify-between gap-2">
                <h3 className="text-sm font-semibold m-0">Widgets</h3>
                {todayRailNav ? (
                    <Button size="sm" onClick={startEditing} data-attr="ticket-sidebar-widgets-edit">
                        <IconPencil />
                        Edit widgets
                    </Button>
                ) : (
                    <LemonButton
                        size="xsmall"
                        type="tertiary"
                        icon={<IconPencil />}
                        onClick={startEditing}
                        data-attr="ticket-sidebar-widgets-edit"
                    >
                        Edit widgets
                    </LemonButton>
                )}
            </div>
            {todayRailNav ? <QuillTicketSidebarWidgetsEditor slots={slots} open={isEditing} /> : null}
            {shown.length === 0 ? (
                <div className="text-xs text-muted-foreground">No widgets to show on this ticket.</div>
            ) : (
                shown.map(({ key, content }) => <Fragment key={key}>{content}</Fragment>)
            )}
        </>
    )
}
