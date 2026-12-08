import type { ToolHooks } from '@/tools/tool-hooks'
import { withPostHogUrl } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'
import { hogFlowPath } from '@/tools/workflows/hogFlowLink'
import { asWorkflowData } from '@/tools/workflows/workflowDataHooks'

// The warning rule stays in this file because the CLI catalog versions a hook by hashing its own source, so a change
// to the rule gives the hook a new version.

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function hasTestSenderLiveWarning(flow: unknown): boolean {
    const warnings = isRecord(flow) ? flow.warnings : undefined
    return (
        Array.isArray(warnings) &&
        warnings.some(
            (warning) =>
                isRecord(warning) &&
                warning.code === 'test_sender_live' &&
                typeof warning.message === 'string' &&
                warning.message.trim() !== ''
        )
    )
}

function keepNoteOnlyWithWarning(result: Record<string, unknown>, flow: unknown): Record<string, unknown> {
    if (!('_agentNote' in result) || hasTestSenderLiveWarning(flow)) {
        return result
    }
    const { _agentNote: _dropped, ...rest } = result
    return rest
}

async function noteAndLink(context: Context, _params: unknown, result: unknown): Promise<unknown> {
    if (!isRecord(result)) {
        return result
    }
    if ('published' in result) {
        return keepNoteOnlyWithWarning(result, result.published === true ? result.workflow : null)
    }
    const id = typeof result.id === 'string' && result.id !== '' ? result.id : null
    if (!id) {
        return keepNoteOnlyWithWarning(result, result)
    }
    const origin = typeof result.origin_product === 'string' ? result.origin_product : null
    const linked = await withPostHogUrl(context, result, hogFlowPath({ id, origin_product: origin }))
    return keepNoteOnlyWithWarning(linked as Record<string, unknown>, result)
}

async function afterResponse(context: Context, params: unknown, result: unknown): Promise<unknown> {
    return asWorkflowData(await noteAndLink(context, params, result))
}

export default { afterResponse } satisfies ToolHooks<unknown>
