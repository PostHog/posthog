import type { AuthProject } from '@/auth/authStore'

export function filterProjects(projects: AuthProject[], query: string): AuthProject[] {
    const needle = query.trim().toLowerCase()
    if (!needle) {
        return projects
    }
    return projects.filter(
        (project) =>
            project.name.toLowerCase().includes(needle) || project.organizationName.toLowerCase().includes(needle)
    )
}
