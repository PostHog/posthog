import type { App } from '@modelcontextprotocol/ext-apps'
import { useCallback, useState } from 'react'

import { type ChatDelivery, copyText, type HomeSendMode, homeSendMode, sendToChat } from './home-view'

export interface AskOutcome {
    target: string
    delivery: ChatDelivery
}

export interface AskInChat {
    mode: HomeSendMode
    pending: string | null
    outcome: AskOutcome | null
    ask: (target: string, text: string) => Promise<ChatDelivery>
}

export function useAskInChat(app: App | null): AskInChat {
    const mode = homeSendMode(app?.getHostCapabilities())
    const [pending, setPending] = useState<string | null>(null)
    const [outcome, setOutcome] = useState<AskOutcome | null>(null)

    const ask = useCallback(
        async (target: string, text: string): Promise<ChatDelivery> => {
            setPending(target)
            setOutcome(null)
            const delivery: ChatDelivery =
                mode === 'message' ? await sendToChat(app, text) : (await copyText(text)) ? 'copied' : 'refused'
            setPending(null)
            setOutcome({ target, delivery })
            return delivery
        },
        [app, mode]
    )

    return { mode, pending, outcome, ask }
}
