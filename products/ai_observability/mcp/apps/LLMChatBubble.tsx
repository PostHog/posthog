import { type ReactElement, useState } from 'react'

import { cn, trackAppEvent } from '@posthog/mcp-ui'
import { Button } from '@posthog/quill'

import type { TraceMessageApi } from '../../frontend/generated/api.schemas'
import { AI_APP_EVENTS } from './appEvents'
import { LLMMessagePart } from './LLMMessagePart'

// A message past either limit opens clamped, so a long session reads at a glance.
const LONG_MESSAGE_CHARS = 400
const LONG_MESSAGE_LINES = 6

function isLongMessage(message: TraceMessageApi): boolean {
    const text = message.parts.flatMap((part) => (part.kind === 'text' ? [part.text] : [])).join('\n')
    return text.length > LONG_MESSAGE_CHARS || text.split('\n').length > LONG_MESSAGE_LINES
}

/** The traditional conversation view's role colors: the user's messages gray, the assistant's blue. */
export function messageToneClass(role: TraceMessageApi['role']): string {
    if (role === 'user') {
        return 'bg-muted'
    }
    return role === 'assistant'
        ? 'border border-(--posthog-brand-blue)/25 bg-(--posthog-brand-blue)/6'
        : 'border bg-background'
}

export interface LLMChatBubbleProps {
    message: TraceMessageApi
    openLink?: (url: string) => void
    className?: string
}

/** A message as the web session conversation draws it: the user's on the right, everything else on the left. */
export function LLMChatBubble({ message, openLink, className }: LLMChatBubbleProps): ReactElement {
    const isLong = isLongMessage(message)
    const [isExpanded, setIsExpanded] = useState(false)
    const isClamped = isLong && !isExpanded
    return (
        <div
            className={cn(
                'flex max-w-[80%] min-w-0 flex-col gap-1 rounded-lg px-3 py-2 text-sm',
                message.role === 'user' ? 'self-end' : 'self-start',
                messageToneClass(message.role),
                message.isInternal && 'text-muted-foreground',
                className
            )}
        >
            {/* Message parts are the customer's prompts and answers, so autocapture must not record them. */}
            <div
                className={cn(
                    'flex min-w-0 flex-col gap-2 ph-no-capture',
                    isClamped &&
                        'max-h-32 overflow-hidden [mask-image:linear-gradient(to_bottom,black_65%,transparent)]'
                )}
            >
                {message.parts.map((part, index) => (
                    <LLMMessagePart key={index} part={part} collapseToolCall openLink={openLink} />
                ))}
            </div>
            {isLong ? (
                <Button
                    variant="link-muted"
                    size="xs"
                    className="self-start px-0"
                    aria-expanded={isExpanded}
                    onClick={() => {
                        if (!isExpanded) {
                            trackAppEvent(AI_APP_EVENTS.sessionMessageExpanded, { role: message.role })
                        }
                        setIsExpanded(!isExpanded)
                    }}
                >
                    {isExpanded ? 'Show less' : 'Show more'}
                </Button>
            ) : null}
        </div>
    )
}
