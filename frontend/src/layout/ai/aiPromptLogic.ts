import { MakeLogicType, afterMount, actions, kea, listeners, path, reducers } from 'kea'
import { router } from 'kea-router'

import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import { AI_PROMPT_HANDOFF_KEY, AiPromptRequest, AiPromptTarget, isCurrentAiPromptRequest } from './aiPromptRequest'

export interface aiPromptLogicValues {
    pendingPrompts: Record<AiPromptTarget, AiPromptRequest | null>
}
export interface aiPromptLogicActions {
    acknowledgePrompt: (id: string) => { id: string }
    requestPrompt: (
        target: AiPromptTarget,
        request: AiPromptRequest
    ) => { target: AiPromptTarget; request: AiPromptRequest }
    consumePrompt: (target: AiPromptTarget, id: string) => { target: AiPromptTarget; id: string }
}
export type aiPromptLogicType = MakeLogicType<aiPromptLogicValues, aiPromptLogicActions>

export const aiPromptLogic = kea<aiPromptLogicType>([
    path(['layout', 'ai', 'aiPromptLogic']),
    actions({
        acknowledgePrompt: (id: string) => ({ id }),
        requestPrompt: (target: AiPromptTarget, request: AiPromptRequest) => ({ target, request }),
        consumePrompt: (target: AiPromptTarget, id: string) => ({ target, id }),
    }),
    reducers({
        pendingPrompts: [
            { scene: null, sidepanel: null } as Record<AiPromptTarget, AiPromptRequest | null>,
            {
                requestPrompt: (state, { target, request }) => ({ ...state, [target]: request }),
                consumePrompt: (state, { target, id }) =>
                    state[target]?.id === id ? { ...state, [target]: null } : state,
            },
        ],
    }),
    listeners(({ actions, values }) => ({
        [router.actionTypes.locationChanged]: ({ pathname }) => {
            const request = values.pendingPrompts.scene
            if (request && removeProjectIdIfPresent(pathname) !== urls.ai()) {
                actions.consumePrompt('scene', request.id)
                actions.acknowledgePrompt(request.id)
            }
        },
        acknowledgePrompt: ({ id }) => {
            try {
                const stored = sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)
                if (stored && JSON.parse(stored)?.id === id) {
                    sessionStorage.removeItem(AI_PROMPT_HANDOFF_KEY)
                }
            } catch {}
        },
    })),
    afterMount(({ actions }) => {
        try {
            const stored = sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)
            if (!stored) {
                return
            }
            const request: AiPromptRequest = JSON.parse(stored)
            if (isCurrentAiPromptRequest(request)) {
                actions.requestPrompt(request.target ?? 'scene', request)
            } else {
                sessionStorage.removeItem(AI_PROMPT_HANDOFF_KEY)
            }
        } catch {
            try {
                sessionStorage.removeItem(AI_PROMPT_HANDOFF_KEY)
            } catch {}
        }
    }),
])
