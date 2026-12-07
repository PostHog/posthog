import type { App } from '@modelcontextprotocol/ext-apps'
import { useState } from 'react'

import {
    Button,
    Callout,
    CalloutActions,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CalloutTitle,
} from '@posthog/quill'

import { type ChatDelivery, firstEventMessage, homeSendMode, sendToChat } from './home-view'
import { type HomeTrack, trackAction } from './track'

type Delivery = 'ready' | 'sending' | ChatDelivery

const DELIVERY_NOTES: Record<Delivery, string | null> = {
    ready: null,
    sending: null,
    sent: 'Sent. Check the chat.',
    copied: "Couldn't send the message to the chat, so it's copied. Paste it in a chat.",
    refused: "Couldn't send the message to the chat. Try again.",
    unconfirmed: "Check the chat. If the message isn't there, send it again.",
}

export function FirstEventBanner({
    projectId,
    app,
    track,
    onDismiss,
}: {
    projectId: number
    app: App | null
    track: HomeTrack
    onDismiss: () => void
}): JSX.Element {
    const canSend = homeSendMode(app?.getHostCapabilities()) === 'message'
    const [delivery, setDelivery] = useState<Delivery>('ready')
    const note = canSend ? DELIVERY_NOTES[delivery] : 'Ask in the chat what PostHog captured.'

    const continueInChat = async (): Promise<void> => {
        setDelivery('sending')
        const delivery = await sendToChat(app, firstEventMessage(projectId))
        setDelivery(delivery)
        trackAction(track, 'continue_in_chat', { sent: delivery === 'sent', delivery })
    }

    return (
        <Callout tone="success" role="status">
            <CalloutIcon />
            <CalloutContent>
                <CalloutTitle>First event received</CalloutTitle>
                {note ? <CalloutDescription>{note}</CalloutDescription> : null}
            </CalloutContent>
            {canSend && delivery !== 'sent' ? (
                <CalloutActions>
                    <Button
                        variant="outline"
                        size="sm"
                        loading={delivery === 'sending'}
                        onClick={() => void continueInChat()}
                    >
                        Continue in chat
                    </Button>
                </CalloutActions>
            ) : null}
            <CalloutClose onClick={onDismiss} />
        </Callout>
    )
}
