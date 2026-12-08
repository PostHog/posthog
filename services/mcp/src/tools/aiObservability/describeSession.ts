import { type LLMSessionData, userText } from 'products/ai_observability/mcp/apps/sessionData'
import { formatCostUsd, formatLatencyMs } from 'products/ai_observability/mcp/apps/traceFormat'

const MAX_MESSAGE_CHARS = 200

/** The text a model reads for a session: one summary line, then each turn with its trace id and what the user sent. */
export function describeSession(data: LLMSessionData): string {
    const { session } = data
    const summary = [
        data.title ? `"${data.title.slice(0, MAX_MESSAGE_CHARS)}"` : 'Untitled session',
        session ? `${session.turnCount} ${session.turnCount === 1 ? 'turn' : 'turns'}` : null,
        session?.durationMs != null ? formatLatencyMs(session.durationMs) : null,
        session?.totals.costUsd != null ? formatCostUsd(session.totals.costUsd) : null,
        session?.erroredTurns ? `${session.erroredTurns} with errors` : null,
        data.person ? `person ${data.person.distinctId}` : null,
    ]
        .filter(Boolean)
        .join(' · ')
    const turns = data.turns.map((turn) => {
        const sent = userText(turn.input)
        return [
            `- ${turn.createdAt}`,
            turn.name,
            turn.totals.latencyMs !== null ? formatLatencyMs(turn.totals.latencyMs) : null,
            turn.hasError ? `error: ${turn.firstError ?? 'yes'}` : null,
            `trace id: ${turn.id}`,
            sent ? `user: ${sent.slice(0, MAX_MESSAGE_CHARS)}` : null,
            turn.messagesFailed ? 'messages could not be read' : null,
        ]
            .filter(Boolean)
            .join(' · ')
    })
    return [
        `Session ${data.id}: ${summary}`,
        ...turns,
        ...(data.nextCursor ? [`More turns follow. Pass cursor "${data.nextCursor}" for the next page.`] : []),
    ].join('\n')
}
