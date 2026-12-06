import type { App } from '@modelcontextprotocol/ext-apps'
import { type CallToolResult, ErrorCode } from '@modelcontextprotocol/sdk/types.js'

import { EXEC_READ_TOOL_NAME, EXEC_TOOL_NAME, EXEC_WRITE_TOOL_NAME } from '../../../../tools/exec-names'
import { APP_DATA_META_KEY } from '../../../types'

export type ToolAccess = 'read' | 'write'

export type PostHogToolCaller = (
    toolName: string,
    input: Record<string, unknown>,
    access: ToolAccess
) => Promise<CallToolResult>

const TOOL_CALL_TIMEOUT_MS = 30_000

// A split connection lists `exec-read` and `exec-write` and refuses `exec`. Any other connection, in single-exec or
// tools mode, refuses `exec-write`, and a host may refuse a dispatcher the server never listed.
const ROUTES: Record<ToolAccess, string[]> = {
    read: [EXEC_READ_TOOL_NAME, EXEC_TOOL_NAME],
    write: [EXEC_WRITE_TOOL_NAME, EXEC_TOOL_NAME],
}

const ERROR_DETAIL = /<posthog-error-detail[^>]*>\n([\s\S]*?)\n<\/posthog-error-detail>/
const UNKNOWN_TOOL = /unknown tool|not found/i

function errorCode(error: unknown): unknown {
    return typeof error === 'object' && error !== null && 'code' in error ? error.code : undefined
}

export function hostCannotCallTools(error: unknown): boolean {
    return errorCode(error) === ErrorCode.MethodNotFound
}

// A write can fail after the server already ran it, so it moves on to the next dispatcher only when the host refuses
// this dispatcher by name. A read can run twice, but a timeout or a lost connection would only repeat the wait.
function movesOn(error: unknown, route: string, access: ToolAccess): boolean {
    const code = errorCode(error)
    if (access === 'write') {
        const message = error instanceof Error ? error.message : ''
        return code === ErrorCode.InvalidParams && message.includes(route) && UNKNOWN_TOOL.test(message)
    }
    return code !== ErrorCode.MethodNotFound && code !== ErrorCode.RequestTimeout && code !== ErrorCode.ConnectionClosed
}

function refusedRoute(result: CallToolResult, route: string): boolean {
    return result.isError === true && textOf(result).includes(`Tool ${route} not found`)
}

function textOf(result: CallToolResult): string {
    return result.content.flatMap((item) => (item.type === 'text' ? [item.text] : [])).join('\n')
}

export function postHogToolCaller(app: Pick<App, 'callServerTool'>, conversationId: string | null): PostHogToolCaller {
    const firstRoute: Record<ToolAccess, number> = { read: 0, write: 0 }
    return async (toolName, input, access) => {
        const command = `call --json ${toolName} ${JSON.stringify(input)}`
        const args = conversationId ? { command, conversation_id: conversationId } : { command }
        let failure: unknown = new Error(`No route reached ${toolName}`)
        for (const route of ROUTES[access].slice(firstRoute[access])) {
            let result: CallToolResult
            try {
                result = await app.callServerTool({ name: route, arguments: args }, { timeout: TOOL_CALL_TIMEOUT_MS })
            } catch (error) {
                if (!movesOn(error, route, access)) {
                    throw error
                }
                failure = error
                continue
            }
            if (refusedRoute(result, route)) {
                failure = new Error(textOf(result))
                continue
            }
            firstRoute[access] = ROUTES[access].indexOf(route)
            return result
        }
        throw failure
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
