import api, { getCookie } from 'lib/api'

import { replicaUrl } from './replica'

export interface ChatAttachment {
    path: string
    text: string
}

function topicFiles(project: number, hog: string): string {
    return `/${replicaUrl(project)}/topics/${encodeURIComponent(hog)}/files/`
}

export async function chatAttachment(path: string, response: Response): Promise<ChatAttachment> {
    const bytes = await response.arrayBuffer()
    let excerpt: string
    try {
        excerpt = Array.from(
            new TextDecoder('utf-8', { fatal: true }).decode(bytes.slice(0, 16004), {
                stream: bytes.byteLength > 16004,
            })
        )
            .slice(0, 4000)
            .join('')
    } catch {
        excerpt = `Binary file, ${bytes.byteLength} bytes.`
    }
    return {
        path,
        text: `File · ${path} (${response.headers.has('x-hogs-revision') ? 'revision ' + response.headers.get('x-hogs-revision') : 'artifact'})\n\n${excerpt}`,
    }
}

export function listChatFiles(project: number, hog: string): Promise<string[]> {
    return api.get(topicFiles(project, hog))
}

export async function attachExisting(project: number, hog: string, path: string): Promise<ChatAttachment> {
    const response = await api.getResponse(
        topicFiles(project, hog) + path.split('/').map(encodeURIComponent).join('/') + '/'
    )
    return chatAttachment(path, response)
}

export async function uploadChatFile(project: number, hog: string, file: File): Promise<ChatAttachment> {
    if (file.size > 16 * 1024 * 1024) {
        throw new Error('Choose a file up to 16 MiB.')
    }
    const existing = new Set(await listChatFiles(project, hog))
    let name = file.name
    const dot = name.lastIndexOf('.')
    for (let i = 2; existing.has(`uploads/${name}`); i++) {
        name = dot > 0 ? `${file.name.slice(0, dot)} (${i})${file.name.slice(dot)}` : `${file.name} (${i})`
    }
    const path = `uploads/${name}`
    const response = await fetch(topicFiles(project, hog) + 'uploads/' + encodeURIComponent(name) + '/', {
        method: 'PUT',
        headers: {
            'Content-Type': 'application/octet-stream',
            'X-CSRFToken': getCookie('posthog_csrftoken') || '',
            'Idempotency-Key': crypto.randomUUID(),
            'x-hogs-base-revision': '0',
        },
        body: file,
    })
    if (!response.ok || response.headers.has('x-hogs-conflict-head')) {
        throw new Error(`Could not attach ${file.name}. Try again.`)
    }
    return chatAttachment(path, response)
}
