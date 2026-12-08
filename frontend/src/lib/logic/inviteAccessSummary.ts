import { OrganizationMembershipLevel } from 'lib/constants'

import { AccessControlLevel, AccessControlResponseType } from '~/types'

import type { InviteRowState } from './inviteLogic'

export type InviteProjectAccess = AccessControlLevel.None | AccessControlLevel.Member | AccessControlLevel.Admin

/** What a dashboard grants someone with no member or role rule of their own. */
export interface InviteDashboardAccess {
    /** The dashboard's own default, if it sets one. */
    objectDefault: AccessControlLevel | null
    /** What applies when the dashboard sets no default (the project-wide dashboard rule or the system default). */
    inherited: AccessControlLevel | null
}

export interface InviteAccessInput {
    invite: Pick<InviteRowState, 'level' | 'private_project_access'>
    accessControlAvailable: boolean
    projects: { id: number; name: string }[]
    currentProjectId: number | null
    /** Default access of each project whose rules have loaded, keyed by project id. */
    projectDefaults: Record<number, string | undefined>
    /** `null` when the invite isn't about a dashboard, `'unknown'` while its rules load or when they fail to. */
    dashboardAccess: InviteDashboardAccess | 'unknown' | null
}

export interface InviteAccessSummary {
    organizationLevel: OrganizationMembershipLevel
    project: { id: number; name: string; access: InviteProjectAccess | 'unknown' } | null
    /** `null` until every other project's default has loaded. */
    otherProjects: { reachable: number; total: number } | null
    dashboard: 'can_view' | 'no_access' | 'unknown' | null
}

const PROJECT_ACCESS_LEVELS: string[] = [AccessControlLevel.None, AccessControlLevel.Member, AccessControlLevel.Admin]

export function dashboardAccessFromResponse(response: AccessControlResponseType): InviteDashboardAccess {
    const defaultRow = response.access_controls.find(
        (control) => control.resource === 'dashboard' && !control.organization_member && !control.role
    )
    return {
        objectDefault: defaultRow?.access_level ?? null,
        inherited: response.inherited_access?.access_level ?? null,
    }
}

function projectAccessFor(projectId: number, input: InviteAccessInput): InviteProjectAccess | 'unknown' {
    const isOrgAdmin = input.invite.level >= OrganizationMembershipLevel.Admin
    if (isOrgAdmin) {
        return AccessControlLevel.Admin
    }
    if (!input.accessControlAvailable) {
        return AccessControlLevel.Member
    }
    // A rule for the member is more specific than the project's default, so it decides.
    const granted = input.invite.private_project_access.find((access) => access.id === projectId)
    if (granted) {
        return granted.level
    }
    const projectDefault = input.projectDefaults[projectId]
    return projectDefault && PROJECT_ACCESS_LEVELS.includes(projectDefault)
        ? (projectDefault as InviteProjectAccess)
        : 'unknown'
}

function dashboardLevelFor(access: InviteDashboardAccess): AccessControlLevel {
    const { objectDefault, inherited } = access
    if (objectDefault) {
        // Mirrors the backend: a dashboard default can't open what the project-wide dashboard rule closes.
        return objectDefault !== AccessControlLevel.None && inherited === AccessControlLevel.None
            ? AccessControlLevel.None
            : objectDefault
    }
    return inherited ?? AccessControlLevel.Editor
}

/** The access a new member gets on joining, resolved the way the backend enforces it for someone with no roles. */
export function getInviteAccessSummary(input: InviteAccessInput): InviteAccessSummary {
    const isOrgAdmin = input.invite.level >= OrganizationMembershipLevel.Admin
    const currentProject = input.projects.find((project) => project.id === input.currentProjectId) ?? null
    const projectAccess = currentProject ? projectAccessFor(currentProject.id, input) : null

    const others = input.projects.filter((project) => project.id !== input.currentProjectId)
    const otherAccess = others.map((project) => projectAccessFor(project.id, input))
    const otherProjects = otherAccess.includes('unknown')
        ? null
        : { reachable: otherAccess.filter((access) => access !== AccessControlLevel.None).length, total: others.length }

    let dashboard: InviteAccessSummary['dashboard'] = null
    if (input.dashboardAccess !== null) {
        if (projectAccess === AccessControlLevel.None) {
            dashboard = 'no_access'
        } else if (isOrgAdmin || !input.accessControlAvailable) {
            dashboard = 'can_view'
        } else if (input.dashboardAccess === 'unknown' || projectAccess === 'unknown') {
            dashboard = 'unknown'
        } else {
            dashboard = dashboardLevelFor(input.dashboardAccess) === AccessControlLevel.None ? 'no_access' : 'can_view'
        }
    }

    return {
        organizationLevel: input.invite.level,
        project: currentProject && projectAccess ? { ...currentProject, access: projectAccess } : null,
        otherProjects,
        dashboard,
    }
}
