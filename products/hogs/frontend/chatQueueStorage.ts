import { buildUserScopedPersistenceConfig } from 'lib/logic/persistence'
import { getCurrentTeamIdOrNone, getCurrentUserIdOrNone } from 'lib/utils/getAppContext'

import type { ChatAttachment } from './chatFiles'
import type { HogChatCommandApi, HogCommandEnvelopeApi } from './generated/api.schemas'

export interface QueuedChatEnvelope extends HogCommandEnvelopeApi {
    command: HogChatCommandApi
}

export interface QueuedChat {
    envelope: QueuedChatEnvelope
    status: 'queued' | 'sending' | 'failed'
    error?: string
    attachments?: ChatAttachment[]
}

function restoredAttachments(saved: unknown): ChatAttachment[] | undefined {
    if (!Array.isArray(saved)) {
        return undefined
    }
    const attachments = saved.filter(
        (item): item is ChatAttachment =>
            typeof item?.path === 'string' &&
            typeof item.text === 'string' &&
            typeof item.binary === 'boolean' &&
            ['boolean', 'undefined'].includes(typeof item.uploaded)
    )
    return attachments.length === saved.length ? attachments : undefined
}

export function chatQueueKey(project: number): string | null {
    if (!getCurrentUserIdOrNone() || getCurrentTeamIdOrNone() !== project) {
        return null
    }
    return buildUserScopedPersistenceConfig('hogs.queued-chat.v1').prefix
}

export function restoreChatQueue(key: string | null): Record<string, QueuedChat> {
    if (!key) {
        return {}
    }
    try {
        const saved: unknown = JSON.parse(sessionStorage.getItem(key) ?? '{}')
        if (!saved || typeof saved !== 'object' || Array.isArray(saved)) {
            return {}
        }
        const queue: Record<string, QueuedChat> = {}
        for (const [hog, chat] of Object.entries(saved)) {
            const envelope = chat?.envelope
            const command = envelope?.command
            if (
                envelope?.topic !== hog ||
                typeof envelope.id !== 'string' ||
                command?.kind !== 'Chat' ||
                typeof command.text !== 'string' ||
                typeof command.message_id !== 'string' ||
                typeof command.task_id !== 'string' ||
                !['queued', 'sending', 'failed'].includes(chat.status)
            ) {
                continue
            }
            const attachments = restoredAttachments(chat.attachments)
            queue[hog] = {
                envelope,
                status: chat.status === 'sending' ? 'queued' : chat.status,
                ...(typeof chat.error === 'string' && { error: chat.error }),
                ...(attachments && { attachments }),
            }
        }
        return queue
    } catch {
        return {}
    }
}

export function saveChatQueue(key: string, queue: Record<string, QueuedChat>): void {
    try {
        if (Object.keys(queue).length) {
            sessionStorage.setItem(key, JSON.stringify(queue))
        } else {
            sessionStorage.removeItem(key)
        }
    } catch {
        // The mounted queue can still deliver when the browser refuses tab storage.
    }
}
