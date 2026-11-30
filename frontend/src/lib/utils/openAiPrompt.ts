import { router } from 'kea-router'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { retryImport } from 'lib/utils/retryImport'

import type { AiPromptRequest } from '~/layout/ai/aiPromptRequest'

export interface OpenAiPromptOptions extends Partial<
    Pick<AiPromptRequest, 'autoSubmit' | 'mode' | 'uiContext' | 'contextItems'>
> {
    target?: 'scene' | 'sidepanel' | 'new-tab'
    isCancelled?: () => boolean
}

type LaunchResult = 'opened' | 'cancelled' | 'failed'

const pendingLaunches = new Map<string, Promise<LaunchResult>>()

export function openAiPrompt(prompt: string, options: OpenAiPromptOptions = {}): Promise<boolean> {
    const startPath = router.values.location.pathname
    const launchOptions: OpenAiPromptOptions = {
        ...options,
        isCancelled: () => router.values.location.pathname !== startPath || !!options.isCancelled?.(),
    }
    const key = `${options.target ?? 'sidepanel'}:${prompt}`
    const pending = pendingLaunches.get(key)
    if (pending) {
        return pending.then((result) =>
            result === 'cancelled' && !launchOptions.isCancelled?.()
                ? openAiPrompt(prompt, launchOptions)
                : result === 'opened'
        )
    }
    const launch = launchAiPrompt(prompt, launchOptions).finally(() => pendingLaunches.delete(key))
    pendingLaunches.set(key, launch)
    return launch.then((result) => result === 'opened')
}

async function launchAiPrompt(prompt: string, options: OpenAiPromptOptions): Promise<LaunchResult> {
    const popup = options.target === 'new-tab' ? window.open('about:blank', '_blank') : undefined
    if (popup) {
        popup.opener = null
    }
    try {
        const { openInAppAiPrompt } = await retryImport(() => import('scenes/max/openInAppAiPrompt'))
        if (options.isCancelled?.()) {
            popup?.close()
            return 'cancelled'
        }
        openInAppAiPrompt(prompt, options, popup)
        return 'opened'
    } catch (error) {
        posthog.captureException(error)
        popup?.close()
        lemonToast.error("Couldn't open PostHog AI. Reload the page to try again.")
        return 'failed'
    }
}
