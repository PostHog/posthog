import { type CredentialNameRule, redactCredentials } from '@/lib/credential-redaction'
import { isRecord } from '@/lib/plain-object'
import { redactEventBag } from '@/lib/trace-redaction'
import type { ToolHooks } from '@/tools/tool-hooks'
import { fenceAsData, withPostHogUrl } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'

import { withAppData, withTextResult } from './textResult'
import { encodeTraceIdSegment, tracePagePath } from './traceIds'

// The request sends only the API's own params, so the raw ids ride along for afterResponse.
type TraceNodeGetParams = {
    id: string
    node_id: string
    timestamp_hint?: string
    rawTraceId?: string
    rawNodeId?: string
}

const CREDENTIAL_NAMES = new Set(['pwd', 'auth', 'authorization', 'jwt', 'sig'])
const CREDENTIAL_FRAGMENTS = ['apikey', 'secret', 'password', 'passwd', 'credential', 'privatekey', 'signature']

// Token counts such as $ai_input_tokens end in "tokens", so only a name that ends in "token" is a credential.
const isStepCredentialName: CredentialNameRule = (name) =>
    CREDENTIAL_NAMES.has(name) || name.endsWith('token') || CREDENTIAL_FRAGMENTS.some((part) => name.includes(part))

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
        redactCredentials(allowed, isStepCredentialName) as Record<string, unknown>,
        tracePagePath(params.rawTraceId ?? params.id, params.timestamp_hint, params.rawNodeId)
    )
    // Recorded messages are anyone's text, so the model reads them fenced. The trace app reads the step from `_meta`.
    return withAppData(withTextResult(withUrl, fenceAsData(JSON.stringify(withUrl), 'trace_step')))
}

export default { beforeRequest, afterResponse } satisfies ToolHooks<TraceNodeGetParams>
