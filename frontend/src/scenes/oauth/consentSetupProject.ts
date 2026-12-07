import type { OrganizationBasicType, TeamBasicType } from '~/types'

import type { OAuthAuthorizationFormValues } from './oauthAuthorizeLogic'

export type SetupProject = { id: number; name: string; organizationName: string }

// The GitHub connection and the setup agent's pull request go to one project, and it has to be a project the person
// just granted the app. A grant of several projects, or one that leaves out the current project, names no such project.
export function consentSetupProject(
    selection: OAuthAuthorizationFormValues,
    projects: TeamBasicType[] | null,
    organizations: OrganizationBasicType[],
    currentProjectId: number | null
): SetupProject | null {
    const projectId =
        selection.access_type === 'teams'
            ? selection.scoped_teams.length === 1
                ? selection.scoped_teams[0]
                : null
            : currentProjectId
    const project = projects?.find((candidate) => candidate.id === projectId)
    const organization = organizations.find((candidate) => candidate.id === project?.organization)
    if (!project || !organization) {
        return null
    }
    if (selection.access_type === 'organizations' && !selection.scoped_organizations.includes(organization.id)) {
        return null
    }
    return { id: project.id, name: project.name, organizationName: organization.name }
}
