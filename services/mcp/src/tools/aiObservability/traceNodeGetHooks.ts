import { isRecord } from '@/lib/plain-object'
import { redactEventBag } from '@/lib/trace-redaction'
import type { ToolHooks } from '@/tools/tool-hooks'
import { withInformationalResponse, withPostHogUrl } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'

import { redactRecorded } from './redactRecorded'
import { withAppData } from './textResult'
import { encodeTraceIdSegment, tracePagePath } from './traceIds'

// The request sends only the API's own params, so the raw ids ride along for afterResponse.
type TraceNodeGetParams = {
    id: string
    node_id: string
    timestamp_hint?: string
    rawTraceId?: string
    rawNodeId?: string
}

function beforeRequest<T extends TraceNodeGetParams>(_context: Context, params: T): T {
    return {
        ...params,
        id: encodeTraceIdSegment(params.id),
        node_id: encodeTraceIdSegment(params.node_id),
        rawTraceId: params.id,
        rawNodeId: params.node_id,
    }
}

async function afterResponse(context: Context, params: TraceNodeGetParams, result: unknown): Promise<unknown> {
    // A raw step keeps only the properties query-llm-trace returns, and recorded tool calls can carry credentials.
    const step = result as Record<string, unknown>
    const allowed = isRecord(step.event) ? { ...step, event: redactEventBag(step.event) } : step
    const withUrl = await withPostHogUrl(
        context,
        redactRecorded(allowed),
        tracePagePath(params.rawTraceId ?? params.id, params.timestamp_hint, params.rawNodeId)
    )
    // The informational marker keeps recorded messages fenced under `call --json` too. The trace app reads `_meta`.
    return withAppData(withInformationalResponse(withUrl, 'trace_step'))
}

export default { beforeRequest, afterResponse } satisfies ToolHooks<TraceNodeGetParams>
