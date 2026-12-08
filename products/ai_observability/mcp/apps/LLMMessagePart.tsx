import { ChevronRight } from 'lucide-react'
import { type ReactElement, type ReactNode, useState } from 'react'

import { trackAppEvent } from '@posthog/mcp-ui'
import { Button } from '@posthog/quill'

import type { TraceMessageApi } from '../../frontend/generated/api.schemas'
import { AI_APP_EVENTS } from './appEvents'
import { LLMTraceJsonTree } from './LLMTraceJsonTree'

function ToolValue({ value }: { value: unknown }): ReactElement {
    return typeof value === 'string' ? (
        <pre className="m-0 whitespace-pre-wrap break-words font-mono text-xs">{value}</pre>
    ) : (
        <LLMTraceJsonTree value={value} />
    )
}

const ARGS_PREVIEW_CHARS = 120

function argsPreview(args: unknown): string {
    const text = typeof args === 'string' ? args : JSON.stringify(args)
    return text && text.length > ARGS_PREVIEW_CHARS ? `${text.slice(0, ARGS_PREVIEW_CHARS)}…` : (text ?? '')
}

type ToolCallPart = Extract<TraceMessageApi['parts'][number], { kind: 'toolCall' }>

// The body mounts only once opened, because a closed <details> still renders its children.
function CollapsedToolCall({ part, children }: { part: ToolCallPart; children: ReactNode }): ReactElement {
    const [isOpen, setIsOpen] = useState(false)
    return (
        <details
            className="group min-w-0 rounded-md border"
            onToggle={(event) => {
                const open = event.currentTarget.open
                setIsOpen(open)
                if (open) {
                    trackAppEvent(AI_APP_EVENTS.sessionToolCallExpanded, { has_result: part.result != null })
                }
            }}
        >
            <summary className="flex cursor-pointer list-none items-center gap-1.5 px-2 py-1 font-mono text-xs pointer-coarse:min-h-11">
                <ChevronRight className="size-3 shrink-0 transition-transform group-open:rotate-90 motion-reduce:transition-none" />
                <span className="shrink-0 font-semibold">{part.name || 'Tool call'}</span>
                <span className="min-w-0 truncate text-muted-foreground">{argsPreview(part.args)}</span>
            </summary>
            {isOpen ? <div className="flex flex-col gap-1 border-t p-2">{children}</div> : null}
        </details>
    )
}

export interface LLMMessagePartProps {
    part: TraceMessageApi['parts'][number]
    /** Folds a tool call to one line with its name and arguments, for views meant to be scanned. */
    collapseToolCall?: boolean
    openLink?: (url: string) => void
}

/** One part of a message: text, reasoning, a tool call or an attachment. */
export function LLMMessagePart({ part, collapseToolCall = false, openLink }: LLMMessagePartProps): ReactElement {
    switch (part.kind) {
        case 'text':
            return <p className="m-0 whitespace-pre-wrap break-words">{part.text}</p>
        case 'thinking':
            return (
                <details className="text-muted-foreground">
                    <summary className="cursor-pointer text-xs">Thinking</summary>
                    <p className="m-0 mt-1 whitespace-pre-wrap break-words">{part.text}</p>
                </details>
            )
        case 'toolCall': {
            const body = (
                <>
                    <ToolValue value={part.args} />
                    {part.result !== null && part.result !== undefined ? (
                        <>
                            <span className="mt-1 text-xs font-semibold text-muted-foreground">Result</span>
                            <ToolValue value={part.result} />
                        </>
                    ) : null}
                </>
            )
            return collapseToolCall ? (
                <CollapsedToolCall part={part}>{body}</CollapsedToolCall>
            ) : (
                <div className="flex flex-col gap-1 rounded-md border p-2">
                    <span className="font-mono text-xs font-semibold">{part.name || 'Tool call'}</span>
                    {body}
                </div>
            )
        }
        case 'attachment':
            return (
                <span className="flex items-center gap-2 text-xs">
                    <span className="truncate">{part.name ?? part.mediaType}</span>
                    {/* The app's CSP blocks embedding media, and a host opens only http(s) links. */}
                    {openLink && part.url && /^https?:\/\//i.test(part.url) ? (
                        <Button variant="link" size="xs" onClick={() => openLink(part.url!)}>
                            Open
                        </Button>
                    ) : null}
                </span>
            )
    }
}
