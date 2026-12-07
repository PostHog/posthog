import { DEMO_PROJECT_NAME } from '@/demo/briefings'
import { useDemoMode } from '@/demo/demoMode'
import { DEMO_ME } from '@/demo/fixtures'

import { useAuthStore } from './authStore'

export interface Viewer {
    name: string
    organizationName: string
    projectName: string
}

export function useViewer(): Viewer {
    const demo = useDemoMode((state) => state.enabled)
    const projectName = useAuthStore((state) => state.projectName)
    const organizationName = useAuthStore(
        (state) => state.projects.find((project) => project.id === state.projectId)?.organizationName
    )
    const name = useAuthStore((state) => state.user?.name)
    if (demo) {
        return { name: DEMO_ME.name, organizationName: '', projectName: DEMO_PROJECT_NAME }
    }
    return { name: name ?? '', organizationName: organizationName ?? '', projectName: projectName ?? '' }
}
