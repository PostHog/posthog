import { getContext } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { retryImport } from 'lib/utils/retryImport'

import type { AiPromptRequest } from '~/layout/ai/aiPromptRequest'

export interface OpenAiPromptOptions extends Partial<
    Pick<
        AiPromptRequest,
        'autoSubmit' | 'requireEmptyComposer' | 'mode' | 'model' | 'uiContext' | 'contextItems' | 'files'
    >
> {
    target?: 'scene' | 'sidepanel' | 'new-tab'
    isCancelled?: () => boolean
    requestId?: string
}

type LaunchResult = 'opened' | 'cancelled' | 'failed'

const pendingLaunches = new Map<string, Promise<LaunchResult>>()

function watchForPageChange(target: OpenAiPromptOptions['target']): { left: () => boolean; stop: () => void } {
    const startPath = router.values.location.pathname
    const startPanel = target === 'sidepanel' || !target ? router.values.hashParams.panel : undefined
    const changed = (): boolean =>
        router.values.location.pathname !== startPath ||
        (startPanel !== undefined && router.values.hashParams.panel !== startPanel)
    let left = false
    const stop = getContext().store.subscribe(() => {
        left = left || changed()
    })
    return { left: () => left || changed(), stop }
}

export function openAiPrompt(prompt: string, options: OpenAiPromptOptions = {}): Promise<boolean> {
    const page = watchForPageChange(options.target)
    const launchOptions: OpenAiPromptOptions = {
        ...options,
        isCancelled: () => page.left() || !!options.isCancelled?.(),
    }
    return launchOnce(prompt, launchOptions).finally(page.stop)
}

function launchOnce(prompt: string, options: OpenAiPromptOptions): Promise<boolean> {
    const key = JSON.stringify([options.target ?? 'sidepanel', options.model, prompt])
    const pending = pendingLaunches.get(key)
    if (pending) {
        return pending.then((result) =>
            result === 'cancelled' && !options.isCancelled?.() ? launchOnce(prompt, options) : result === 'opened'
        )
    }
    const launch = launchAiPrompt(prompt, options).finally(() => pendingLaunches.delete(key))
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
