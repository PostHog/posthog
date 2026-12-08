import { APIScopeObject, AccessControlLevel, AccessControlMembersResponse, AccessControlRolesResponse } from '~/types'

export type ScopeType = 'default' | 'role' | 'member' | 'service_account'

/** Why a subject falls back to the level they do, as the settings UI phrases it. Derived from the
 * entry's inherited_access provenance by inheritedReasonOf(). */
export type InheritedReason = 'project_default' | 'role_override' | 'organization_admin' | null

export type AccessControlRoleEntry = AccessControlRolesResponse['results'][number]
export type AccessControlMemberEntry = AccessControlMembersResponse['results'][number]

export type AccessControlSettingsEntry = AccessControlRoleEntry | AccessControlMemberEntry

export type AccessControlsTab = 'defaults' | 'roles' | 'members' | 'service_accounts'

export type AccessControlFilters = {
    roleIds: string[]
    memberIds: string[]
    resourceKeys: APIScopeObject[]
    ruleLevels: AccessControlLevel[]
}
