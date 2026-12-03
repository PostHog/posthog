import { router } from 'kea-router'

import { uuid } from 'lib/utils/dom'
import { getCurrentTeamId, getCurrentUserIdOrNone } from 'lib/utils/getAppContext'
import type { OpenAiPromptOptions } from 'lib/utils/openAiPrompt'
import { urls } from 'scenes/urls'

import { MAX_SIDE_PANEL_ID } from '~/layout/ai/aiPanelIds'
import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { AI_PROMPT_HANDOFF_KEY, AiPromptRequest, AiPromptTarget } from '~/layout/ai/aiPromptRequest'
import { attachedContextLogic } from '~/layout/ai/attachedContextLogic'
import { runnerPanelLogic } from '~/layout/ai/runnerPanelLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { SidePanelTab } from '~/types'

import { maxContextLogic } from './maxContextLogic'

function buildAiPromptRequest(prompt: string, options: OpenAiPromptOptions): AiPromptRequest {
    return {
        id: options.requestId ?? uuid(),
        createdAt: Date.now(),
        projectId: getCurrentTeamId(),
        userId: getCurrentUserIdOrNone(),
        prompt,
        autoSubmit: options.autoSubmit ?? true,
        requireEmptyComposer: options.requireEmptyComposer,
        mode: options.mode,
        model: options.model,
        uiContext: options.uiContext ?? maxContextLogic.findMounted()?.values.compiledContext ?? undefined,
        contextItems:
            options.contextItems ??
            (options.uiContext ? undefined : attachedContextLogic.findMounted()?.values.contextItems),
        files: options.files,
    }
}

function handOffToNewTab(request: AiPromptRequest, popup: Window): boolean {
    try {
        popup.sessionStorage.setItem(AI_PROMPT_HANDOFF_KEY, JSON.stringify({ ...request, files: undefined }))
        popup.location.href = urls.absolute(urls.currentProject(urls.ai()))
        return true
    } catch {
        popup.close()
        return false
    }
}

function showAiPromptTarget(target: AiPromptTarget): void {
    const runner = runnerPanelLogic.findMounted({ panelId: target === 'sidepanel' ? MAX_SIDE_PANEL_ID : undefined })
    runner?.actions.clearActiveCreation()
    runner?.actions.setHistoryExpanded(false)
    if (target === 'sidepanel') {
        sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max)
    } else {
        if (sidePanelStateLogic.values.selectedTab === SidePanelTab.Max && sidePanelStateLogic.values.sidePanelOpen) {
            sidePanelStateLogic.actions.closeSidePanel(SidePanelTab.Max)
        }
        router.actions.push(urls.ai())
    }
}

export function openInAppAiPrompt(prompt: string, options: OpenAiPromptOptions, popup?: Window | null): void {
    const request = buildAiPromptRequest(prompt, options)
    if (options.target === 'new-tab' && popup && handOffToNewTab(request, popup)) {
        return
    }
    const target = options.target === 'scene' || options.target === 'new-tab' ? 'scene' : 'sidepanel'
    showAiPromptTarget(target)
    try {
        sessionStorage.setItem(AI_PROMPT_HANDOFF_KEY, JSON.stringify({ ...request, files: undefined, target }))
    } catch {}
    aiPromptLogic.actions.requestPrompt(target, request)
}
