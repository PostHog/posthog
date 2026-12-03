import { getCurrentTeamId, getCurrentUserIdOrNone } from 'lib/utils/getAppContext'
import type { MaxUIContext } from 'scenes/max/maxTypes'

import type { AgentMode } from '~/queries/schema/schema-assistant-messages'

import type { AttachedContextItem } from './attachedContext'

export type AiPromptTarget = 'scene' | 'sidepanel'

export interface AiPromptRequest {
    id: string
    createdAt: number
    projectId: number
    userId: string | null
    prompt: string
    autoSubmit: boolean
    requireEmptyComposer?: boolean
    model?: string
    target?: AiPromptTarget
    mode?: AgentMode | null
    uiContext?: Partial<MaxUIContext>
    contextItems?: AttachedContextItem[]
    files?: File[]
}

export const AI_PROMPT_HANDOFF_KEY = 'posthog.pending_in_app_ai_prompt'

const AI_PROMPT_TARGETS = new Set<AiPromptTarget | undefined>([undefined, 'scene', 'sidepanel'])

function hasAiPromptRequestShape(request: AiPromptRequest): boolean {
    return (
        typeof request.id === 'string' &&
        typeof request.prompt === 'string' &&
        typeof request.autoSubmit === 'boolean' &&
        AI_PROMPT_TARGETS.has(request.target)
    )
}

function belongsToCurrentSession(request: AiPromptRequest): boolean {
    const age = Date.now() - request.createdAt
    return (
        request.projectId === getCurrentTeamId() &&
        !!request.userId &&
        request.userId === getCurrentUserIdOrNone() &&
        age >= 0 &&
        age < 60000
    )
}

export function isCurrentAiPromptRequest(value: unknown): value is AiPromptRequest {
    return (
        !!value &&
        typeof value === 'object' &&
        hasAiPromptRequestShape(value as AiPromptRequest) &&
        belongsToCurrentSession(value as AiPromptRequest)
    )
}

export function clearPendingAiPrompt(): void {
    try {
        sessionStorage.removeItem(AI_PROMPT_HANDOFF_KEY)
    } catch {}
}
