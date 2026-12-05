import api from 'lib/api'

import { replicaUrl } from './replica'

interface Attempt {
    id: string
    task_id: string
    started_at?: string | null
    finished_at: string | null
    status?: string
    logs?: string
}

export async function chatRunBinding(
    project: number,
    hog: string,
    thread: string,
    signal?: AbortSignal,
    revision?: number
): Promise<{ task: string; attempts: Attempt[] } | null> {
    const query = revision === undefined ? '' : `?revision=${revision}`
    const history = await api.get<{ attempts: Attempt[] }>(
        `${replicaUrl(project)}/topics/${hog}/tasks/${thread}/conversation/${query}`,
        { signal }
    )
    const task = history.attempts.at(-1)?.task_id
    return task ? { task, attempts: history.attempts } : null
}
