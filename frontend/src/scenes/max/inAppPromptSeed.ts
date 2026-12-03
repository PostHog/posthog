import type { AiPromptRequest } from '~/layout/ai/aiPromptRequest'

import type { ComposerSeed } from 'products/posthog_ai/frontend/api/logics'

export function inAppPromptSeed(request: AiPromptRequest, dataProcessingAccepted: boolean): ComposerSeed {
    return {
        prompt: request.prompt,
        autoSubmit: request.autoSubmit && dataProcessingAccepted,
        requireEmptyComposer: request.requireEmptyComposer,
        handoffRequestId: request.id,
        model: request.model,
        files: request.files,
        contextItems: request.contextItems
            ? request.contextItems.length
                ? request.contextItems
                : undefined
            : request.uiContext
              ? [{ type: 'text', label: 'Chat context', value: JSON.stringify(request.uiContext) }]
              : undefined,
    }
}
