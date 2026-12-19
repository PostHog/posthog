import { fullName } from 'lib/utils/strings'

import type { OrganizationMemberType, RoleType } from '~/types'

import { type TicketAssignee, encodeAssigneeEntry } from './types'

/** A person or role as a menu option: its encoded value, the assignee it sets, and what the row shows. */
export interface AssigneeOption {
    value: string
    assignee: NonNullable<TicketAssignee>
    name: string
    email?: string
}

export function memberAssigneeOption(member: OrganizationMemberType): AssigneeOption {
    const assignee = { type: 'user' as const, id: member.user.id }
    return {
        value: encodeAssigneeEntry(assignee),
        assignee,
        name: fullName(member.user) || member.user.email,
        email: member.user.email,
    }
}

export function roleAssigneeOption(role: RoleType): AssigneeOption {
    const assignee = { type: 'role' as const, id: role.id }
    return { value: encodeAssigneeEntry(assignee), assignee, name: role.name }
}
