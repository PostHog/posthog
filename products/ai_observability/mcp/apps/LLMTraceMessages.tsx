import { type ReactElement, useState } from 'react'

import { cn } from '@posthog/mcp-ui'
import { Button } from '@posthog/quill'

import type { TraceMessageApi } from '../../frontend/generated/api.schemas'
import { messageToneClass } from './LLMChatBubble'
import { LLMMessagePart } from './LLMMessagePart'

export interface LLMTraceMessagesProps {
    messages: TraceMessageApi[]
    /** Starts at the last user message, as the web trace page opens a step's input. */
    startAtLastUser: boolean
    openLink?: (url: string) => void
}

function lastUserIndex(messages: TraceMessageApi[]): number {
    for (let index = messages.length - 1; index > 0; index--) {
        if (messages[index]?.role === 'user') {
            return index
        }
    }
    return 0
}

export function LLMTraceMessages({ messages, startAtLastUser, openLink }: LLMTraceMessagesProps): ReactElement {
    const [showEarlier, setShowEarlier] = useState(false)
    const start = startAtLastUser && !showEarlier ? lastUserIndex(messages) : 0

    return (
        <div className="flex flex-col gap-3">
            {start > 0 ? (
                <Button variant="outline" size="sm" className="self-start" onClick={() => setShowEarlier(true)}>
                    Show {start} earlier {start === 1 ? 'message' : 'messages'}
                </Button>
            ) : null}
            {messages.slice(start).map((message) => (
                <section
                    key={message.id}
                    className={cn('flex flex-col gap-1.5 rounded-lg px-3 py-2', messageToneClass(message.role))}
                >
                    <span className="font-mono text-xs font-semibold uppercase text-muted-foreground">
                        {message.role}
                    </span>
                    {/* Message parts are the customer's prompts and answers, so autocapture must not record them. */}
                    <div className="flex flex-col gap-2 text-sm ph-no-capture">
                        {message.parts.map((part, index) => (
                            <LLMMessagePart key={index} part={part} openLink={openLink} />
                        ))}
                    </div>
                </section>
            ))}
        </div>
    )
}
