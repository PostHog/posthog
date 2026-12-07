import { dayjs } from 'lib/dayjs'

import {
    BulkUpdateTagsActionEnumApi,
    type PatchedTicketUpdateRequestApi,
} from 'products/conversations/frontend/generated/api.schemas'

import { isSameAssigneeEntry, type TicketAssignee } from '../../components/Assignee/types'
import type { Ticket, TicketPriority, TicketStatus } from '../../types'

export interface TicketFieldEdits {
    status: TicketStatus | null
    priority: TicketPriority | null
    assignee: TicketAssignee
    tags: string[]
    snoozedUntil: string | null
}

// Only fields that differ from the saved ticket go in the PATCH: sending an unchanged field would
// overwrite whatever a teammate saved to it since this page last loaded the ticket.
export function changedTicketFields(edits: TicketFieldEdits, ticket: Ticket): PatchedTicketUpdateRequestApi {
    const changes: PatchedTicketUpdateRequestApi = {}
    if (edits.status && edits.status !== ticket.status) {
        changes.status = edits.status
    }
    if (edits.priority && edits.priority !== ticket.priority) {
        changes.priority = edits.priority
    }
    if (!isSameAssigneeEntry(edits.assignee ?? 'unassigned', ticket.assignee ?? 'unassigned')) {
        changes.assignee = edits.assignee
    }
    // Tags go as the change, not the list: `add` and `remove` apply to the ticket's tags as the server
    // holds them, so a tag a workflow or teammate added since this page loaded the ticket survives. A
    // request takes one mode, so a save that both adds and removes sends the whole list.
    const savedTags = ticket.tags || []
    const addedTags = edits.tags.filter((tag) => !savedTags.includes(tag))
    const removedTags = savedTags.filter((tag) => !edits.tags.includes(tag))
    if (addedTags.length > 0 && removedTags.length > 0) {
        changes.tags = edits.tags
    } else if (addedTags.length > 0) {
        changes.tags = addedTags
        changes.tags_mode = BulkUpdateTagsActionEnumApi.Add
    } else if (removedTags.length > 0) {
        changes.tags = removedTags
        changes.tags_mode = BulkUpdateTagsActionEnumApi.Remove
    }
    const snoozedUnix = edits.snoozedUntil ? dayjs(edits.snoozedUntil).unix() : null
    const savedSnoozedUnix = ticket.snoozed_until ? dayjs(ticket.snoozed_until).unix() : null
    if (snoozedUnix !== savedSnoozedUnix) {
        changes.snoozed_until = edits.snoozedUntil
    }
    return changes
}
