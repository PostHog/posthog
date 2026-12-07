import type { ToolHooks } from '@/tools/tool-hooks'
import { withPostHogUrl } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'

import { withTextResult } from './textResult'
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
    const withUrl = await withPostHogUrl(
        context,
        result as Record<string, unknown>,
        tracePagePath(params.rawTraceId ?? params.id, params.timestamp_hint, params.rawNodeId)
    )
    // A tool without its own app returns no structured content, so the trace app parses this step from the text.
    return withTextResult(withUrl, JSON.stringify(withUrl))
}

export default { beforeRequest, afterResponse } satisfies ToolHooks<TraceNodeGetParams>
