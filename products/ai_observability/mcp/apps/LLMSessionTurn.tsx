import type { ReactElement, ReactNode } from 'react'

import { cn } from '@posthog/mcp-ui'
import { Button } from '@posthog/quill'

import type { TraceMessageApi, TracePreviewMissingReasonApi, TraceTurnApi } from '../../frontend/generated/api.schemas'
import { LLMChatBubble } from './LLMChatBubble'
import { LLMTraceJsonTree } from './LLMTraceJsonTree'
import { LLMTraceKindGlyph } from './LLMTraceKindGlyph'
import type { LLMSessionTurn as LLMSessionTurnData } from './sessionData'
import { compactStatParts, formatLatencyMs } from './traceFormat'

const MISSING_TEXT: Record<TracePreviewMissingReasonApi, string> = {
    too_large: 'Part of this turn is too large to show here. Open the trace to read it.',
    timed_out: "Part of this turn didn't load in time. Open the trace to read it.",
}

// The conversation leaves system prompts out, as the web session page does.
function conversational(side: TraceTurnApi['input']): TraceMessageApi[] {
    return side?.kind === 'messages' ? side.messages.filter((message) => message.role !== 'system') : []
}

export interface LLMSessionTurnProps {
    turn: LLMSessionTurnData
    /** Hides tool calls, tool results and reasoning, leaving what the user and the assistant said. */
    conversationOnly: boolean
    /** Opens the turn's trace, which holds the turn's input and output together. */
    onOpenTrace?: () => void
    openLink?: (url: string) => void
}

/** One turn of a session as the web conversation draws it: chat bubbles, then a chip that opens the turn's trace. */
export function LLMSessionTurn({ turn, conversationOnly, onOpenTrace, openLink }: LLMSessionTurnProps): ReactElement {
    const timedMessageId =
        conversational(turn.input).find((message) => message.role === 'user' && !message.isInternal)?.id ?? null
    const stats = compactStatParts(turn.totals).map((part) => part.text)

    const timing = (
        <span className="flex shrink-0 gap-1 pt-2 text-[10px] text-muted-foreground" title={turn.createdAt}>
            {new Date(turn.createdAt).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}
            {turn.totals.latencyMs !== null ? (
                <>
                    <span aria-hidden>·</span>
                    <span className={cn(turn.waitSlow && 'text-warning-foreground')}>
                        {formatLatencyMs(turn.totals.latencyMs)}
                    </span>
                </>
            ) : null}
        </span>
    )

    const renderSide = (side: TraceTurnApi['input'], title: string): ReactNode => {
        if (side?.kind === 'json') {
            return (
                <section className="flex flex-col gap-1 self-start">
                    <span className="text-xs font-semibold text-muted-foreground">{title}</span>
                    <LLMTraceJsonTree value={side.value} />
                </section>
            )
        }
        return conversational(side)
            .filter((message) => !conversationOnly || !message.isInternal)
            .map((message) => {
                const bubble = (
                    <LLMChatBubble
                        key={message.id}
                        message={message}
                        openLink={openLink}
                        className={message.id === timedMessageId ? 'max-w-[76%]' : undefined}
                    />
                )
                // The timing sits in the room that the user bubble's narrower cap leaves on its left.
                return message.id === timedMessageId ? (
                    <div key={message.id} className="flex items-start justify-end gap-2">
                        {timing}
                        {bubble}
                    </div>
                ) : (
                    bubble
                )
            })
    }

    const missing = [turn.inputMissingReason, turn.outputMissingReason].filter(
        (reason): reason is TracePreviewMissingReasonApi => reason !== null
    )
    const isEmpty = !turn.messagesFailed && turn.input === null && turn.output === null && missing.length === 0

    return (
        <li className="flex flex-col gap-3">
            {timedMessageId === null ? <div className="flex justify-end">{timing}</div> : null}
            {renderSide(turn.input, 'Input')}
            {renderSide(turn.output, 'Output')}
            {missing.length > 0 ? (
                <p className="m-0 text-xs text-muted-foreground">{MISSING_TEXT[missing[0]!]}</p>
            ) : null}
            {isEmpty ? <p className="m-0 text-xs text-muted-foreground">This turn has no messages to show.</p> : null}
            {turn.messagesFailed ? (
                <p className="m-0 text-xs text-muted-foreground">
                    Couldn't load this turn's messages. Open its trace to see them.
                </p>
            ) : null}
            {turn.hasError && turn.firstError ? (
                <pre className="m-0 whitespace-pre-wrap break-words rounded-md border border-destructive p-2 font-mono text-xs text-destructive-foreground ph-no-capture">
                    {turn.firstError}
                </pre>
            ) : null}
            {onOpenTrace ? (
                <Button
                    variant="outline"
                    size="xs"
                    className="max-w-full self-start pointer-coarse:min-h-11"
                    title="Open trace"
                    onClick={onOpenTrace}
                >
                    <LLMTraceKindGlyph kind="trace" />
                    {/* The name is one the customer sets, so autocapture must not record it. */}
                    {turn.name ? <span className="truncate ph-no-capture">{turn.name}</span> : null}
                    {stats.length > 0 ? (
                        <span className="shrink-0 font-mono text-muted-foreground">
                            {turn.name ? ' · ' : ''}
                            {stats.join(' · ')}
                        </span>
                    ) : null}
                </Button>
            ) : null}
        </li>
    )
}
