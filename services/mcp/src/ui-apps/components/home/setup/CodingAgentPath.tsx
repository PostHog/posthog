import type { App } from '@modelcontextprotocol/ext-apps'
import { MessageSquare } from 'lucide-react'
import { useState } from 'react'

import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Text } from '@posthog/quill'

import type { HomeSetup } from '../../../apps/home-data'
import { homeSendMode, sendToChat } from '../home-view'
import { type HomeTrack, trackAction } from '../track'
import { CopyableText } from './CopyableText'
import { sendsPromptHere } from './setup-paths'

type SendState = 'idle' | 'sending' | 'sent' | 'unconfirmed'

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
        const sent = await sendToChat(app, prompt)
        setSend(sent ? 'sent' : 'unconfirmed')
        trackAction(track, 'set_up_here', { sent })
    }

    return (
        <Card>
            <CardHeader>
                <CardTitle>
                    <h3>Use a coding agent</h3>
                </CardTitle>
                <CardDescription>
                    {canSend
                        ? "Send this prompt to the chat, and the agent installs PostHog in your app's folder and checks that the first event arrives. To use another coding agent, copy the prompt instead."
                        : "Paste this prompt into a coding agent such as Claude Code, Codex or Cursor, running in your app's folder. The agent installs PostHog and checks that the first event arrives."}
                </CardDescription>
            </CardHeader>
            <CardContent className="flex flex-col gap-2">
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
                {send === 'sent' || send === 'unconfirmed' ? (
                    <Text size="sm" variant="muted" role="status">
                        {send === 'sent'
                            ? 'Check the chat to follow the setup.'
                            : "Check the chat. If the prompt isn't there, copy it and send it yourself."}
                    </Text>
                ) : null}
            </CardContent>
        </Card>
    )
}
