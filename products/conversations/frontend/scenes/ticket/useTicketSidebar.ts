import { useActions, useValues } from 'kea'

import { type userLogicValues, userLogic } from 'scenes/userLogic'

import {
    type supportTicketSceneLogicType,
    type supportTicketSceneLogicValues,
    supportTicketSceneLogic,
} from './supportTicketSceneLogic'

export type TicketSidebarState = Pick<
    supportTicketSceneLogicValues,
    | 'ticket'
    | 'status'
    | 'priority'
    | 'assignee'
    | 'tags'
    | 'snoozedUntil'
    | 'ticketUpdating'
    | 'ticketDeleting'
    | 'deleteDisabledReason'
> &
    Pick<
        supportTicketSceneLogicType['actions'],
        | 'setStatus'
        | 'setPriority'
        | 'setAssignee'
        | 'setTags'
        | 'setSnoozedUntil'
        | 'deleteTicket'
        | 'confirmDeleteTicket'
    > &
    Pick<userLogicValues, 'user'>

/** The ticket fields and setters both ticket sidebars, LemonUI and quill, read from the scene logic. */
export function useTicketSidebar(ticketId: string): TicketSidebarState {
    const logic = supportTicketSceneLogic({ id: ticketId })
    const {
        ticket,
        status,
        priority,
        assignee,
        tags,
        snoozedUntil,
        ticketUpdating,
        ticketDeleting,
        deleteDisabledReason,
    } = useValues(logic)
    const { setStatus, setPriority, setAssignee, setTags, setSnoozedUntil, deleteTicket, confirmDeleteTicket } =
        useActions(logic)
    const { user } = useValues(userLogic)

    return {
        ticket,
        status,
        priority,
        assignee,
        tags,
        snoozedUntil,
        ticketUpdating,
        ticketDeleting,
        deleteDisabledReason: deleteDisabledReason ?? (ticketDeleting ? 'Deleting ticket…' : undefined),
        setStatus,
        setPriority,
        setAssignee,
        setTags,
        setSnoozedUntil,
        deleteTicket,
        confirmDeleteTicket,
        user,
    }
}
