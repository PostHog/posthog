import { MakeLogicType, afterMount, actions, kea, listeners, path, reducers } from 'kea'
import { router } from 'kea-router'

import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { SidePanelTab } from '~/types'

import { AI_PROMPT_HANDOFF_KEY, AiPromptRequest, AiPromptTarget, isCurrentAiPromptRequest } from './aiPromptRequest'

export interface aiPromptLogicValues {
    pendingPrompts: Record<AiPromptTarget, AiPromptRequest | null>
}
export interface aiPromptLogicActions {
    acknowledgePrompt: (id: string, applied?: boolean) => { id: string; applied: boolean }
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
        acknowledgePrompt: (id: string, applied = false) => ({ id, applied }),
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
    listeners(({ actions, values, cache }) => {
        const dropQueued = (target: AiPromptTarget): void => {
            const request = values.pendingPrompts[target]
            if (request) {
                actions.consumePrompt(target, request.id)
                actions.acknowledgePrompt(request.id)
            }
        }
        return {
            requestPrompt: ({ target }) => {
                if (target === 'sidepanel') {
                    cache.sidepanelPath = router.values.location.pathname
                }
            },
            [router.actionTypes.locationChanged]: ({ pathname }) => {
                if (removeProjectIdIfPresent(pathname) !== urls.ai() || router.values.searchParams.task) {
                    dropQueued('scene')
                }
                if (pathname !== cache.sidepanelPath) {
                    dropQueued('sidepanel')
                }
            },
            [sidePanelStateLogic.actionTypes.setSidePanelOpen]: ({ open }) => {
                if (!open) {
                    dropQueued('sidepanel')
                }
            },
            [sidePanelStateLogic.actionTypes.openSidePanel]: ({ tab }) => {
                if (tab !== SidePanelTab.Max) {
                    dropQueued('sidepanel')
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
        }
    }),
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
