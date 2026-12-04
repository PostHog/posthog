export interface RoutineStepView {
    id: string
    kind: 'trigger' | 'ai' | 'wait' | 'branch' | 'step'
    title: string
    prompt?: string
    uses?: string[]
    detail?: string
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
