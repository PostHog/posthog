import { userHasAccess } from 'lib/utils/accessControlUtils'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { TicketSidebarWidgetSlot } from '../TicketSidebarWidgets/ticketSidebarLayout'
import { RecentLlmChatsPanel } from './RecentLlmChatsPanel'

export function recentLlmChatsSlot(personId: string | undefined): TicketSidebarWidgetSlot {
    // The traces endpoint refuses a viewer without AI observability access, and no retry changes that.
    if (!userHasAccess(AccessControlResourceType.LlmAnalytics, AccessControlLevel.Viewer)) {
        return { content: null, unavailableReason: "You don't have access to AI observability in this project." }
    }
    return {
        content: personId ? <RecentLlmChatsPanel personId={personId} /> : null,
        unavailableReason: 'This ticket has no linked person.',
    }
}
