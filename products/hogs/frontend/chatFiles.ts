import api, { getCookie } from 'lib/api'

import { getHogsV1FileReadUrl, getHogsV1FileWriteUrl, hogsV1Files } from './generated/api'
import { hogFilePath } from './hogFileData'
import { HogNotice, submitCommand } from './replica'

export interface ChatAttachment {
    path: string
    text: string
    binary: boolean
    uploaded?: boolean
}

function fileUrl(project: number, hog: string, path: string): string {
    return getHogsV1FileReadUrl(String(project), encodeURIComponent(hog), hogFilePath(path))
}

export async function chatAttachment(path: string, response: Response): Promise<ChatAttachment> {
    return attachmentFromBytes(path, await response.arrayBuffer(), response.headers.get('x-hogs-revision'))
}

function attachmentFromBytes(path: string, bytes: ArrayBuffer, revision: string | null): ChatAttachment {
    let excerpt: string
    let binary = false
    try {
        excerpt = Array.from(
            new TextDecoder('utf-8', { fatal: true }).decode(bytes.slice(0, 16004), {
                stream: bytes.byteLength > 16004,
            })
        )
            .slice(0, 4000)
            .join('')
    } catch {
        binary = true
        excerpt = `Saved in this Hog's files at ${path}. It is not a text file, so its contents are not included.`
    }
    return {
        path,
        binary,
        text: `File · ${path} (${revision !== null ? 'revision ' + revision : 'artifact'})\n\n${excerpt}`,
    }
}

function sameBytes(left: ArrayBuffer, right: ArrayBuffer): boolean {
    if (left.byteLength !== right.byteLength) {
        return false
    }
    const a = new Uint8Array(left)
    const b = new Uint8Array(right)
    return a.every((byte, index) => byte === b[index])
}

async function matchingUpload(
    project: number,
    hog: string,
    path: string,
    bytes: ArrayBuffer
): Promise<ChatAttachment | null> {
    const response = await api.getResponse(fileUrl(project, hog, path))
    const stored = await response.arrayBuffer()
    return sameBytes(stored, bytes) ? attachmentFromBytes(path, stored, response.headers.get('x-hogs-revision')) : null
}

export function mentionsFile(text: string, path: string): boolean {
    return text.includes(`File · ${path} (`)
}

export function unusedUploads(paths: string[], attachedPaths: string[], texts: string[]): string[] {
    return [...new Set(paths)].filter(
        (path) => !attachedPaths.includes(path) && !texts.some((text) => mentionsFile(text, path))
    )
}

export function deleteChatUpload(project: number, hog: string, path: string): Promise<void> {
    return submitCommand(project, { id: crypto.randomUUID(), topic: hog, command: { kind: 'DeleteFile', path } })
}

export function listChatFiles(project: number, hog: string): Promise<string[]> {
    return hogsV1Files(String(project), encodeURIComponent(hog))
}

export async function attachExisting(project: number, hog: string, path: string): Promise<ChatAttachment> {
    return chatAttachment(path, await api.getResponse(fileUrl(project, hog, path)))
}

export async function uploadChatFile(project: number, hog: string, file: File): Promise<ChatAttachment> {
    if (file.size > 16 * 1024 * 1024) {
        throw new HogNotice('Choose a file up to 16 MB.')
    }
    const existing = new Set(await listChatFiles(project, hog))
    const bytes = await file.arrayBuffer()
    let name = file.name
    const dot = name.lastIndexOf('.')
    for (let i = 2; existing.has(`uploads/${name}`); i++) {
        const match = await matchingUpload(project, hog, `uploads/${name}`, bytes)
        if (match) {
            return match
        }
        name = dot > 0 ? `${file.name.slice(0, dot)} (${i})${file.name.slice(dot)}` : `${file.name} (${i})`
    }
    const path = `uploads/${name}`
    const response = await fetch(getHogsV1FileWriteUrl(String(project), encodeURIComponent(hog), hogFilePath(path)), {
        method: 'PUT',
        headers: {
            'Content-Type': 'application/octet-stream',
            'X-CSRFToken': getCookie('posthog_csrftoken') || '',
            'Idempotency-Key': crypto.randomUUID(),
            'x-hogs-base-revision': '0',
        },
        body: bytes,
    })
    if (!response.ok || response.headers.has('x-hogs-conflict-head')) {
        throw new HogNotice(`Could not attach ${file.name}. Try again.`)
    }
    return { ...(await chatAttachment(path, response)), uploaded: true }
}
