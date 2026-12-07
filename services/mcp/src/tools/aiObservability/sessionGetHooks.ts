import type { ToolHooks } from '@/tools/tool-hooks'
import { withPostHogUrl } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'

import type {
    SessionListItemApi,
    SessionPeopleListApi,
    SessionPreviewListApi,
    SessionTurnPageApi,
    TraceTurnListApi,
} from 'products/ai_observability/frontend/generated/api.schemas'
import type { LLMSessionData } from 'products/ai_observability/mcp/apps/sessionData'

import { describeSession } from './describeSession'
import { withTextResult } from './textResult'
import { encodeTraceIdSegment, sessionPagePath } from './traceIds'

// The request sends only the API's own params, so the raw id rides along for afterResponse.
type SessionGetParams = { id: string; timestamp_hint?: string; rawSessionId?: string }

function beforeRequest<T extends SessionGetParams>(_context: Context, params: T): T {
    return { ...params, id: encodeTraceIdSegment(params.id), rawSessionId: params.id }
}

// The header and the turns' messages are extras, so a failed read leaves them out rather than failing the session.
const orNull = <T>(promise: Promise<T>): Promise<T | null> => promise.catch(() => null)

// The session page reads its header and each turn's messages from these endpoints too, so the app shows the same.
async function afterResponse(context: Context, params: SessionGetParams, result: unknown): Promise<unknown> {
    const page = result as SessionTurnPageApi
    const sessionId = params.rawSessionId ?? params.id
    const projectId = await context.stateManager.getProjectId()
    const base = `/api/projects/${encodeURIComponent(String(projectId))}/ai_observability`
    const createdAts = page.items.map((turn) => turn.createdAt).sort()
    const post = <T>(path: string, body: Record<string, unknown>): Promise<T | null> =>
        orNull(context.api.request<T>({ method: 'POST', path: `${base}/${path}`, body, idempotent: true }))

    const [session, previews, people, sides] = await Promise.all([
        orNull(
            context.api.request<SessionListItemApi>({
                method: 'GET',
                path: `${base}/sessions/${params.id}/`,
                query: { timestamp_hint: params.timestamp_hint },
            })
        ),
        post<SessionPreviewListApi>('sessions/previews/', { session_ids: [sessionId] }),
        post<SessionPeopleListApi>('sessions/people/', { session_ids: [sessionId] }),
        page.items.length > 0
            ? post<TraceTurnListApi>('traces/turns/', {
                  trace_ids: page.items.map((turn) => turn.id),
                  earliest_created_at: createdAts[0],
                  latest_created_at: createdAts[createdAts.length - 1],
              })
            : null,
    ])

    const sideByTrace = new Map(sides?.items.map((side) => [side.traceId, side]))
    const data: LLMSessionData = {
        id: sessionId,
        session,
        title: previews?.items[0]?.input ?? null,
        person: people?.items[0]?.person ?? null,
        turns: page.items.map((turn) => {
            const side = sideByTrace.get(turn.id)
            return {
                ...turn,
                input: side?.input ?? null,
                output: side?.output ?? null,
                inputMissingReason: side?.inputMissingReason ?? null,
                outputMissingReason: side?.outputMissingReason ?? null,
            }
        }),
        nextCursor: page.nextCursor,
    }
    const path = sessionPagePath(sessionId, session?.firstSeen ?? params.timestamp_hint)
    return withTextResult(await withPostHogUrl(context, data, path), describeSession(data))
}

export default { beforeRequest, afterResponse } satisfies ToolHooks<SessionGetParams>
