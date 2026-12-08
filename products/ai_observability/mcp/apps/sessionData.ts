import type {
    SessionListItemApi,
    SessionTurnApi,
    TracePersonApi,
    TraceTurnApi,
} from '../../frontend/generated/api.schemas'

/** A session turn with what the user sent and the answer, read from the traces' turns. */
export type LLMSessionTurn = SessionTurnApi &
    Pick<TraceTurnApi, 'input' | 'output' | 'inputMissingReason' | 'outputMissingReason'> & {
        /** True when the read of this turn's messages failed, as opposed to a turn with nothing to show. */
        messagesFailed?: boolean
    }

/** What llma-session-get returns: the session page's header and one page of its turns. */
export interface LLMSessionData {
    id: string
    /** The session's facts, or null when they could not be read. */
    session: SessionListItemApi | null
    /** The user's first message, as the session list titles it. */
    title: string | null
    person: TracePersonApi | null
    turns: LLMSessionTurn[]
    nextCursor: string | null
    _posthogUrl?: string
}

/** The text of the last user message a side holds, which is what the user sent in a turn. */
export function userText(side: TraceTurnApi['input']): string | null {
    if (side?.kind !== 'messages') {
        return null
    }
    const message = [...side.messages].reverse().find((candidate) => candidate.role === 'user')
    const texts = message?.parts.flatMap((part) => (part.kind === 'text' ? [part.text] : [])) ?? []
    return texts.length > 0 ? texts.join('\n') : null
}
