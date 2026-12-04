export interface RoutineStepView {
    id: string
    kind: 'trigger' | 'ai' | 'tool' | 'wait' | 'branch' | 'step'
    title: string
    prompt?: string
    uses?: string[]
    detail?: string
    arguments?: [string, string][]
}

interface FlowAction {
    id?: string
    name?: string
    type?: string
    description?: string
    config?: {
        type?: string
        template_id?: string
        inputs?: Record<string, { value?: unknown } | undefined>
        delay_duration?: string
    }
}

const scopes: Record<string, string> = {
    read_only: 'PostHog, read only',
    full_access: 'PostHog, read and write',
    none: '',
}

function input(action: FlowAction, key: string): unknown {
    return action.config?.inputs?.[key]?.value
}

export function routineSteps(
    actions: unknown,
    triggerText: string,
    connectorNames: Map<string, string>
): RoutineStepView[] {
    if (!Array.isArray(actions)) {
        return []
    }
    return (actions as FlowAction[])
        .filter((action) => action.type !== 'exit')
        .map((action, index): RoutineStepView => {
            const id = action.id ?? String(index)
            const name = action.name?.trim() || 'Step'
            if (action.type === 'trigger') {
                return {
                    id,
                    kind: 'trigger',
                    title: action.config?.type === 'manual' ? 'When someone presses Run now' : triggerText || name,
                }
            }
            if (action.config?.template_id === 'template-posthog-create-task') {
                const prompt = input(action, 'prompt')
                const connectors = input(action, 'connectors')
                const scope = input(action, 'posthog_mcp_scopes')
                return {
                    id,
                    kind: 'ai',
                    title: 'Asks an agent',
                    prompt: typeof prompt === 'string' && prompt.trim() ? prompt.trim() : undefined,
                    uses: [
                        ...(Array.isArray(connectors)
                            ? connectors.map((c) => connectorNames.get(String(c)) ?? 'A connected app')
                            : []),
                        ...(typeof scope === 'string' && scopes[scope] !== undefined
                            ? [scopes[scope]].filter(Boolean)
                            : []),
                    ],
                }
            }
            if (action.config?.template_id === 'template-posthog-call-mcp-tool') {
                const tool = input(action, 'tool')
                const server = input(action, 'server')
                const args = input(action, 'arguments')
                return {
                    id,
                    kind: 'tool',
                    title: name,
                    detail: typeof tool === 'string' ? tool : undefined,
                    uses: server ? [connectorNames.get(String(server)) ?? 'A connected app'] : [],
                    arguments:
                        args && typeof args === 'object' && !Array.isArray(args)
                            ? Object.entries(args).map(([key, value]) => [
                                  key,
                                  typeof value === 'string' ? value : JSON.stringify(value),
                              ])
                            : [],
                }
            }
            if (action.type === 'delay' || action.type?.startsWith('wait_until')) {
                return {
                    id,
                    kind: 'wait',
                    title: action.config?.delay_duration ? `Waits ${action.config.delay_duration}` : name,
                }
            }
            if (action.type?.endsWith('branch')) {
                return { id, kind: 'branch', title: name, detail: action.description || undefined }
            }
            return { id, kind: 'step', title: name, detail: action.description || undefined }
        })
}

export function runResultPrefix(workflowId: string, runId: string): string {
    return `Routine results/${workflowId}/${runId}/`
}

export type RunOutputView = { kind: 'links'; items: { title: string; url?: string }[] } | { kind: 'text'; text: string }

function parse(text: string): unknown {
    try {
        return JSON.parse(text)
    } catch {
        return undefined
    }
}

export function readRunOutput(raw: string, markdown: boolean): RunOutputView {
    if (markdown) {
        return { kind: 'text', text: raw }
    }
    const value = parse(raw) as { content?: { type?: string; text?: string }[] } | undefined
    const text = Array.isArray(value?.content)
        ? value.content.map((part) => (typeof part.text === 'string' ? part.text : '')).join('\n')
        : raw
    const inner = parse(text) as { results?: Record<string, unknown>[] } | Record<string, unknown>[] | undefined
    const rows = Array.isArray(inner) ? inner : Array.isArray(inner?.results) ? inner.results : undefined
    const items = rows
        ?.filter((row) => row && typeof row.title === 'string')
        .map((row) => {
            const url = [row.contentUrl, row.url, row.link].find((v) => typeof v === 'string') as string | undefined
            return { title: row.title as string, url }
        })
    if (items?.length) {
        return { kind: 'links', items }
    }
    const pretty = inner !== undefined ? JSON.stringify(inner, null, 2) : text
    return { kind: 'text', text: pretty }
}
