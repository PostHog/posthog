import type { App } from '@modelcontextprotocol/ext-apps'
import type { CallToolResult } from '@modelcontextprotocol/sdk/types.js'

import type { HomeExecTools } from '../../../apps/home-data'
import { APP_DATA_META_KEY } from '../../../types'

export type ToolAccess = 'read' | 'write'

export type PostHogToolCaller = (
    toolName: string,
    input: Record<string, unknown>,
    access: ToolAccess
) => Promise<CallToolResult>

const TOOL_CALL_TIMEOUT_MS = 30_000

const ERROR_DETAIL = /<posthog-error-detail[^>]*>\n([\s\S]*?)\n<\/posthog-error-detail>/

function textOf(result: CallToolResult): string {
    return result.content.flatMap((item) => (item.type === 'text' ? [item.text] : [])).join('\n')
}

export function postHogToolCaller(
    app: Pick<App, 'callServerTool'>,
    execTools: HomeExecTools,
    conversationId: string | null
): PostHogToolCaller {
    return (toolName, input, access) => {
        const command = `call --json ${toolName} ${JSON.stringify(input)}`
        const args = conversationId ? { command, conversation_id: conversationId } : { command }
        return app.callServerTool({ name: execTools[access], arguments: args }, { timeout: TOOL_CALL_TIMEOUT_MS })
    }
}

export function toolJson(result: CallToolResult): unknown {
    if (result.isError) {
        return undefined
    }
    if (result.structuredContent !== undefined) {
        return result.structuredContent
    }
    const appData = result._meta?.[APP_DATA_META_KEY]
    if (appData !== undefined && appData !== null) {
        return appData
    }
    for (const item of result.content) {
        if (item.type !== 'text') {
            continue
        }
        try {
            const parsed: unknown = JSON.parse(item.text)
            if (typeof parsed === 'object' && parsed !== null) {
                return parsed
            }
        } catch {
            // A guidance notice or a project warning can sit beside the JSON as its own text block.
        }
    }
    return undefined
}

// The server fences the API's own reason as JSON inside this tag, so the reason reaches the user as PostHog wrote it.
export function toolErrorDetail(result: CallToolResult): string | null {
    const fenced = ERROR_DETAIL.exec(textOf(result))?.[1]
    if (!fenced) {
        return null
    }
    try {
        const parsed: unknown = JSON.parse(fenced)
        const detail = typeof parsed === 'object' && parsed !== null ? (parsed as { detail?: unknown }).detail : null
        return typeof detail === 'string' && detail ? detail : null
    } catch {
        return null
    }
}
