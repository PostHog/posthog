export interface RunStep {
    title: string
    status?: string
    input?: unknown
    output?: unknown
}

export function readRunLog(logs: string): { messages: string[]; steps: RunStep[] } {
    const messages: string[] = []
    const steps = new Map<string, RunStep>()
    for (const line of logs.split('\n')) {
        if (!line) {
            continue
        }
        try {
            const { notification } = JSON.parse(line)
            const update = notification?.params?.update
            if (update?.sessionUpdate === 'agent_message_chunk' && typeof update.content?.text === 'string') {
                messages.push(update.content.text)
            } else if (
                notification?.method === '_posthog/user_message' &&
                typeof notification.params?.content === 'string'
            ) {
                messages.push('\n' + notification.params.content + '\n')
            } else if (update?.toolCallId && ['tool_call', 'tool_call_update'].includes(update.sessionUpdate)) {
                const prior = steps.get(update.toolCallId)
                steps.set(update.toolCallId, {
                    title: update.title || prior?.title || 'Tool call',
                    status: update.status ?? prior?.status,
                    input: update.rawInput ?? prior?.input,
                    output: update.rawOutput ?? prior?.output,
                })
            }
        } catch {
            continue
        }
    }
    return { messages, steps: [...steps.values()] }
}
