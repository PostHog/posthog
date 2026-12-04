import { ActivityLog } from 'lib/components/ActivityLog/ActivityLog'

import { ActivityScope } from '~/types'

import { TicketSidebarPanel } from '../../components/TicketSidebarWidgets/TicketSidebarPanel'

interface TicketActivityPanelProps {
    ticketId: string
}

export function TicketActivityPanel({ ticketId }: TicketActivityPanelProps): JSX.Element {
    return (
        <TicketSidebarPanel title="Ticket activity history">
            <div className="max-h-96 overflow-auto">
                <ActivityLog scope={ActivityScope.TICKET} id={ticketId} />
            </div>
        </TicketSidebarPanel>
    )
}
