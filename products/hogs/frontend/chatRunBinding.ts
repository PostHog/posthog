import api from 'lib/api'

import { hogsTopicsRetrieve } from './generated/api'
import { replicaUrl } from './replica'

interface Attempt {
    id: string
    started_at?: string | null
    finished_at: string | null
    logs?: string
}

export async function chatRunBinding(
    project: number,
    hog: string,
    thread: string,
    signal?: AbortSignal
): Promise<{ task: string; attempts: Attempt[] } | null> {
    const [{ conversation_id }, history] = await Promise.all([
        hogsTopicsRetrieve(String(project), hog, undefined, { signal }),
        api.get<{ attempts: Attempt[] }>(`${replicaUrl(project)}/topics/${hog}/tasks/${thread}/conversation/`, {
            signal,
        }),
    ])
    return conversation_id && history.attempts.length ? { task: conversation_id, attempts: history.attempts } : null
}
