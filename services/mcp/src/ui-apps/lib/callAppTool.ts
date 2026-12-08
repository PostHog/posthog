import type { App } from '@modelcontextprotocol/ext-apps'
import type { CallToolResult } from '@modelcontextprotocol/sdk/types.js'

import { EXEC_READ_TOOL_NAME, EXEC_TOOL_NAME } from '../../tools/exec-names'
import { APP_DATA_META_KEY } from '../types'

function resultText(result: CallToolResult): string | undefined {
    return result.content.find((item) => item.type === 'text')?.text
}

// `call --json` answers a tool that fences recorded data with `{ content }`: a notice, then the JSON inside a tag.
const FENCED_JSON = /\n<([\w-]+) informational="true" instructional="false">\n([\s\S]*)\n<\/\1>$/

function readData<T>(result: CallToolResult): T | null {
    const data = result._meta?.[APP_DATA_META_KEY] ?? result.structuredContent
    if (data !== undefined && data !== null) {
        return data as T
    }
    try {
        const parsed = JSON.parse(resultText(result) ?? '') as { content?: unknown } | null
        const fenced = typeof parsed?.content === 'string' ? FENCED_JSON.exec(parsed.content) : null
        return (fenced ? JSON.parse(fenced[2]!) : parsed) as T
    } catch {
        return null
    }
}

/** A tool error the server returned, as opposed to a call the host refused. */
export class AppToolError extends Error {}

/**
 * Calls a server tool from an app and returns its data. A connection that lists only `exec` may refuse a direct
 * call to a tool it never listed, or answer in text the app cannot parse, so this falls back to `call --json`
 * through `exec-read`, then `exec`.
 */
export async function callAppTool<T>(
    app: Pick<App, 'callServerTool'>,
    name: string,
    args: Record<string, unknown>
): Promise<T> {
    const command = { command: `call --json ${name} ${JSON.stringify(args)}` }
    // A host can refuse an unlisted tool with an error result instead of a rejection, so error results fall through too.
    let toolError: AppToolError | undefined
    let lastError: unknown = new Error(`${name} returned no data`)
    for (const request of [
        { name, arguments: args },
        { name: EXEC_READ_TOOL_NAME, arguments: command },
        { name: EXEC_TOOL_NAME, arguments: command },
    ]) {
        let result: CallToolResult
        try {
            result = await app.callServerTool(request)
        } catch (error) {
            lastError = error
            continue
        }
        if (result.isError) {
            toolError ??= new AppToolError(resultText(result) ?? `${name} failed`)
            continue
        }
        const data = readData<T>(result)
        if (data !== null) {
            return data
        }
    }
    throw toolError ?? lastError
}
