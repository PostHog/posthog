interface ToolResultLink {
    id: string
    title: string
    url: string
}

function jsonObject(input: unknown): Record<string, unknown> | undefined {
    if (typeof input === 'string') {
        try {
            input = JSON.parse(input)
        } catch {
            return undefined
        }
    }
    return input && typeof input === 'object' && !Array.isArray(input) ? (input as Record<string, unknown>) : undefined
}

export function chatToolResults(logs: string): ToolResultLink[] {
    const titles = new Map<string, string>()
    const results = new Map<string, ToolResultLink>()
    for (const line of logs.split('\n')) {
        const notification = jsonObject(jsonObject(line)?.notification)
        const update = jsonObject(jsonObject(notification?.params)?.update)
        if (
            !update ||
            notification?.method !== 'session/update' ||
            !['tool_call', 'tool_call_update'].includes(String(update.sessionUpdate)) ||
            typeof update.toolCallId !== 'string'
        ) {
            continue
        }
        if (typeof update.title === 'string') {
            titles.set(update.toolCallId, update.title)
        }
        if (update.status !== 'completed') {
            continue
        }
        const output =
            jsonObject(update.rawOutput) ?? jsonObject(jsonObject(jsonObject(update._meta)?.claudeCode)?.toolResponse)
        if (!output || output.isError) {
            continue
        }
        const meta = jsonObject(output._meta)
        const uri = jsonObject(meta?.ui)?.resourceUri ?? meta?.['ui/resourceUri']
        const url =
            jsonObject(meta?.['com.posthog.mcp/app_data'])?._posthogUrl ??
            jsonObject(output.structuredContent)?._posthogUrl
        if (
            typeof uri !== 'string' ||
            !uri.startsWith('ui://') ||
            typeof url !== 'string' ||
            !/^https?:\/\//i.test(url)
        ) {
            continue
        }
        results.set(url, { id: update.toolCallId, title: titles.get(update.toolCallId) ?? 'Tool result', url })
    }
    return [...results.values()]
}
