import { useValues } from 'kea'
import { useCallback } from 'react'

import api from 'lib/api'

import { hogContext } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { replicaUrl } from './replica'
import { HogsResource, useHogsResource } from './useHogsResource'

interface Artifact {
    task: string
    run: string
    id: string
    name: string
    kind: string
}
export interface HogFileEntry {
    path: string
    url: string
    artifact?: Artifact
}

export function useHogFiles(
    project: number,
    hog: string,
    enabled = true
): HogsResource<HogFileEntry[]> & { warning?: string } {
    const base = `${replicaUrl(project)}/topics/${hog}`
    const { hogs } = useValues(hogsLogic({ project }))
    const snapshot = hogs?.[hog]
    const result = useHogsResource(
        useCallback(
            async (signal: AbortSignal) => {
                if (!enabled) {
                    return { entries: [] as HogFileEntry[], warning: undefined }
                }
                const [pathList, artifactList] = await Promise.allSettled([
                    api.get<string[]>(`${base}/files/`, { signal }),
                    api.get<Artifact[]>(`${base}/artifacts/`, { signal }),
                ])
                if (pathList.status === 'rejected' && artifactList.status === 'rejected') {
                    throw pathList.reason
                }
                const paths = pathList.status === 'fulfilled' ? pathList.value : []
                const artifacts = artifactList.status === 'fulfilled' ? artifactList.value : []
                const warning =
                    pathList.status === 'rejected'
                        ? 'Could not load Hog files.'
                        : artifactList.status === 'rejected'
                          ? 'Could not load task files.'
                          : undefined
                const entries: HogFileEntry[] = paths.map((path) => ({
                    path,
                    url: `${base}/files/${path.split('/').map(encodeURIComponent).join('/')}/`,
                }))
                const tasks = snapshot ? (hogContext(snapshot).tasks ?? []) : []
                const taskNames = new Map(
                    tasks.map((task) => [task.id, task.title.trim().replace(/[/\\]/g, '-') || 'Untitled'])
                )
                const usedPaths = new Set(paths)
                const folderCounts = new Map<string, number>()
                for (const id of new Set(artifacts.map((artifact) => artifact.task))) {
                    const title = (taskNames.get(id) ?? 'Removed task').toLowerCase()
                    folderCounts.set(title, (folderCounts.get(title) ?? 0) + 1)
                }
                for (const artifact of artifacts) {
                    const title = taskNames.get(artifact.task) ?? 'Removed task'
                    const folder =
                        (folderCounts.get(title.toLowerCase()) ?? 0) > 1
                            ? title + ' · ' + artifact.task.slice(0, 6)
                            : title
                    const dir = `tasks/${folder}`
                    const name = artifact.name.trim().replace(/[/\\]/g, '-') || 'Untitled'
                    const dot = name.lastIndexOf('.')
                    let path = `${dir}/${name}`
                    for (let n = 2; usedPaths.has(path); n++) {
                        path =
                            dot > 0 ? `${dir}/${name.slice(0, dot)} (${n})${name.slice(dot)}` : `${dir}/${name} (${n})`
                    }
                    usedPaths.add(path)
                    entries.push({
                        path,
                        url: `${base}/artifacts/${artifact.task}/${artifact.run}/${artifact.id}/`,
                        artifact,
                    })
                }
                return { entries: entries.sort((a, b) => a.path.localeCompare(b.path)), warning }
            },
            [base, snapshot, enabled]
        )
    )
    return { value: result.value?.entries, warning: result.value?.warning, error: result.error, retry: result.retry }
}
