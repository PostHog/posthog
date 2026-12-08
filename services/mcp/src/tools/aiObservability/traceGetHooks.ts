import type { ToolHooks } from '@/tools/tool-hooks'
import { fenceAsData, withPostHogUrl } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'

import type { TraceApi } from 'products/ai_observability/frontend/generated/api.schemas'

import { describeTrace } from './describeTrace'
import { withTextResult } from './textResult'
import { encodeTraceIdSegment, tracePagePath } from './traceIds'

type TraceGetParams = { id: string }

function beforeRequest<T extends TraceGetParams>(_context: Context, params: T): T {
    return { ...params, id: encodeTraceIdSegment(params.id) }
}

async function afterResponse(context: Context, _params: TraceGetParams, result: unknown): Promise<unknown> {
    const trace = result as TraceApi
    // The description quotes captured messages and step names, which anyone sending events can write.
    return withTextResult(
        await withPostHogUrl(context, trace, tracePagePath(trace.id, trace.createdAt)),
        fenceAsData(describeTrace(trace), 'trace')
    )
}

export default { beforeRequest, afterResponse } satisfies ToolHooks<TraceGetParams>
