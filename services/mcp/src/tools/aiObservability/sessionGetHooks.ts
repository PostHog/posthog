import type { ToolHooks } from '@/tools/tool-hooks'
import { fenceAsData, withPostHogUrl } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'

import type {
    SessionListItemApi,
    SessionPeopleListApi,
    SessionPreviewListApi,
    SessionTurnApi,
    SessionTurnPageApi,
    TraceTurnListApi,
} from 'products/ai_observability/frontend/generated/api.schemas'
import type { LLMSessionData } from 'products/ai_observability/mcp/apps/sessionData'

import { describeSession } from './describeSession'
import { redactRecorded } from './redactRecorded'
import { withTextResult } from './textResult'
import { encodeTraceIdSegment, sessionPagePath } from './traceIds'

// The request sends only the API's own params, so the raw id rides along for afterResponse.
type SessionGetParams = { id: string; timestamp_hint?: string; rawSessionId?: string }

function beforeRequest<T extends SessionGetParams>(_context: Context, params: T): T {
    return { ...params, id: encodeTraceIdSegment(params.id), rawSessionId: params.id }
}

// The header and the turns' messages are extras, so a failed read leaves them out rather than failing the session.
const orNull = <T>(promise: Promise<T>): Promise<T | null> => promise.catch(() => null)

// `traces/turns/` reads at most 20 traces spanning at most 30 days, as the web session's turnSidesBatches splits them.
const TURNS_MAX_IDS = 20
const TURNS_MAX_SPAN_MS = 30 * 24 * 60 * 60 * 1000

function turnBatches(turns: SessionTurnApi[]): SessionTurnApi[][] {
    const batches: SessionTurnApi[][] = []
    for (const turn of [...turns].sort((a, b) => Date.parse(a.createdAt) - Date.parse(b.createdAt))) {
        const batch = batches[batches.length - 1]
        if (
            batch &&
            batch.length < TURNS_MAX_IDS &&
            Date.parse(turn.createdAt) - Date.parse(batch[0]!.createdAt) <= TURNS_MAX_SPAN_MS
        ) {
            batch.push(turn)
        } else {
            batches.push([turn])
        }
    }
    return batches
}

// The session page reads its header and each turn's messages from these endpoints too, so the app shows the same.
async function afterResponse(context: Context, params: SessionGetParams, result: unknown): Promise<unknown> {
    const page = result as SessionTurnPageApi
    const sessionId = params.rawSessionId ?? params.id
    const projectId = await context.stateManager.getProjectId()
    const base = `/api/projects/${encodeURIComponent(String(projectId))}/ai_observability`
    const post = <T>(path: string, body: Record<string, unknown>): Promise<T | null> =>
        orNull(context.api.request<T>({ method: 'POST', path: `${base}/${path}`, body, idempotent: true }))

    const [session, previews, people, sideBatches] = await Promise.all([
        orNull(
            context.api.request<SessionListItemApi>({
                method: 'GET',
                path: `${base}/sessions/${params.id}/`,
                query: { timestamp_hint: params.timestamp_hint },
            })
        ),
        post<SessionPreviewListApi>('sessions/previews/', { session_ids: [sessionId] }),
        post<SessionPeopleListApi>('sessions/people/', { session_ids: [sessionId] }),
        Promise.all(
            turnBatches(page.items).map(async (batch) => ({
                batch,
                sides: await post<TraceTurnListApi>('traces/turns/', {
                    trace_ids: batch.map((turn) => turn.id),
                    earliest_created_at: batch[0]!.createdAt,
                    latest_created_at: batch[batch.length - 1]!.createdAt,
                }),
            }))
        ),
    ])

    const sideByTrace = new Map(
        sideBatches.flatMap(({ sides }) => sides?.items.map((side) => [side.traceId, side]) ?? [])
    )
    const failedIds = new Set(sideBatches.flatMap(({ batch, sides }) => (sides ? [] : batch.map((turn) => turn.id))))
    // An upstream error can echo the request's credentials.
    const firstErrors = redactRecorded(page.items.map((turn) => turn.firstError))
    const data: LLMSessionData = {
        id: sessionId,
        session,
        title: previews?.items[0]?.input ?? null,
        person: people?.items[0]?.person ?? null,
        turns: page.items.map((turn, index) => {
            const side = sideByTrace.get(turn.id)
            return {
                ...turn,
                firstError: firstErrors[index] ?? null,
                input: side?.input ?? null,
                output: side?.output ?? null,
                inputMissingReason: side?.inputMissingReason ?? null,
                outputMissingReason: side?.outputMissingReason ?? null,
                ...(failedIds.has(turn.id) ? { messagesFailed: true } : {}),
            }
        }),
        nextCursor: page.nextCursor,
    }
    const path = sessionPagePath(sessionId, session?.firstSeen ?? params.timestamp_hint)
    // The description quotes captured messages, which anyone sending events can write.
    return withTextResult(await withPostHogUrl(context, data, path), fenceAsData(describeSession(data), 'session'))
}

export default { beforeRequest, afterResponse } satisfies ToolHooks<SessionGetParams>
