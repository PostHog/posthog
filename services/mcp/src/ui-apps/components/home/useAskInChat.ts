import type { App } from '@modelcontextprotocol/ext-apps'
import { useCallback, useState } from 'react'

import { type HomeSendMode, homeSendMode, sendToChat } from './home-view'

export interface AskOutcome {
    target: string
    sent: boolean
}

export interface AskInChat {
    mode: HomeSendMode
    pending: string | null
    outcome: AskOutcome | null
    ask: (target: string, text: string) => Promise<boolean>
}

async function copyText(text: string): Promise<boolean> {
    try {
        await navigator.clipboard.writeText(text)
        return true
    } catch {
        return false
    }
}

export function useAskInChat(app: App | null): AskInChat {
    const mode = homeSendMode(app?.getHostCapabilities())
    const [pending, setPending] = useState<string | null>(null)
    const [outcome, setOutcome] = useState<AskOutcome | null>(null)

    const ask = useCallback(
        async (target: string, text: string): Promise<boolean> => {
            setPending(target)
            setOutcome(null)
            const sent = mode === 'message' ? await sendToChat(app, text) : await copyText(text)
            setPending(null)
            setOutcome({ target, sent })
            return sent
        },
        [app, mode]
    )

    return { mode, pending, outcome, ask }
}
