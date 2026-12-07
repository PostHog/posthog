import type { OrganizationMemberType, RoleType } from '~/types'

import type { TicketAssigneeRequestApi } from '../../generated/api.schemas'

export type TicketAssignee = TicketAssigneeRequestApi | null

// `'me'` is a dynamic, per-viewer token: it filters to whoever is currently
// signed in, resolved server-side against `request.user`. Unlike a concrete
// `{ type: 'user', id }` entry it stays correct when a saved view is shared, so
// a "My tickets" view means each teammate's own tickets rather than the
// creator's. It's a filter-only concept — a ticket's actual assignee is always
// a concrete user/role, never `'me'`.
export type AssigneeFilterEntry = 'unassigned' | 'me' | { type: 'user' | 'role'; id: string | number }

export function toTicketAssignee(entry: Exclude<AssigneeFilterEntry, string>): NonNullable<TicketAssignee> {
    return entry.type === 'user' ? { type: 'user', id: Number(entry.id) } : { type: 'role', id: String(entry.id) }
}

/** An assignee filter entry as a string, for URLs, menu values and React keys: the token itself, or `type:id`. */
export function encodeAssigneeEntry(entry: AssigneeFilterEntry): string {
    return typeof entry === 'string' ? entry : `${entry.type}:${entry.id}`
}

export function isSameAssigneeEntry(a: AssigneeFilterEntry, b: AssigneeFilterEntry): boolean {
    // String tokens ('unassigned', 'me') only match the identical token, never a concrete user/role.
    if (typeof a === 'string' || typeof b === 'string') {
        return a === b
    }
    return a.type === b.type && String(a.id) === String(b.id)
}

/** Mirrors the entry cap the tickets list endpoint applies to the `assignee` param. */
export const MAX_ASSIGNEE_FILTER_ENTRIES = 100

export type UserAssignee = {
    id: number
    type: 'user'
    user: OrganizationMemberType['user']
}

export type RoleAssignee = {
    id: string
    type: 'role'
    role: RoleType
}

export type Assignee = UserAssignee | RoleAssignee | null
