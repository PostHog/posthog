import type { App } from '@modelcontextprotocol/ext-apps'
import { MessageSquare } from 'lucide-react'
import { useState } from 'react'

import * as robotHoggie from '@posthog/brand/hoggies/png/robot'
import { Button, Text } from '@posthog/quill'

import type { HomeSetup } from '../../../apps/home-data'
import { type ChatDelivery, homeSendMode, sendToChat } from '../home-view'
import { type HomeTrack, trackAction } from '../track'
import { CopyableText } from './CopyableText'
import { sendsPromptHere } from './setup-paths'
import { SetupCard } from './SetupCard'

type SendState = 'idle' | 'sending' | ChatDelivery

const SEND_NOTES: Partial<Record<SendState, string>> = {
    sent: 'Check the chat to follow the setup.',
    copied: "Couldn't send the prompt to the chat, so it's copied. Paste it in a chat.",
    refused: "Couldn't send the prompt to the chat. Copy it and send it yourself.",
    unconfirmed: "Check the chat. If the prompt isn't there, copy it and send it yourself.",
}

export function CodingAgentPath({
    prompt,
    shellAccess,
    app,
    track,
}: {
    prompt: string
    shellAccess: HomeSetup['shell_access']
    app: App | null
    track: HomeTrack
}): JSX.Element {
    const [send, setSend] = useState<SendState>('idle')
    const canSend = sendsPromptHere(shellAccess) && homeSendMode(app?.getHostCapabilities()) === 'message'

    const setUpHere = async (): Promise<void> => {
        setSend('sending')
        const delivery = await sendToChat(app, prompt)
        setSend(delivery)
        trackAction(track, 'set_up_here', { sent: delivery === 'sent', delivery })
    }

    return (
        <SetupCard title="Use a coding agent" image={robotHoggie}>
            <CopyableText
                text={prompt}
                label="Setup prompt"
                copyLabel="Copy prompt"
                rows={2}
                onCopy={(copied) => trackAction(track, 'copy_hog_prompt', { copied })}
                action={
                    canSend ? (
                        <Button variant="primary" loading={send === 'sending'} onClick={() => void setUpHere()}>
                            <MessageSquare />
                            Set it up here
                        </Button>
                    ) : null
                }
            />
            {SEND_NOTES[send] ? (
                <Text size="sm" variant={send === 'refused' ? 'destructive' : 'muted'} role="status">
                    {SEND_NOTES[send]}
                </Text>
            ) : null}
        </SetupCard>
    )
}
