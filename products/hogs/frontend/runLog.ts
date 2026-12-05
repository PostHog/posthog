export interface RunStep {
    id: string
    title: string
    tool: string
    label: string
    detail: string
    status?: string
    input?: unknown
    output?: unknown
    internal: boolean
}

const INTERNAL_TOOLS = new Set(['StructuredOutput', 'TodoWrite', 'ToolSearch', 'task_summary_update'])

function sentence(text: string): string {
    const trimmed = text.trim().replace(/\s+/g, ' ')
    return trimmed ? trimmed[0].toUpperCase() + trimmed.slice(1) : ''
}

function toolName(title: string, meta: unknown): string {
    const name =
        meta && typeof meta === 'object' && 'claudeCode' in meta
            ? (meta as { claudeCode?: { toolName?: unknown } }).claudeCode?.toolName
            : undefined
    const raw = typeof name === 'string' && name ? name : title
    return raw.replace(/^mcp__[^_]+(?:-[^_]+)*__/, '')
}

export function describeStep(
    title: string,
    tool: string,
    input: unknown
): Pick<RunStep, 'label' | 'detail' | 'internal'> {
    const args = input && typeof input === 'object' ? (input as Record<string, unknown>) : {}
    const internal = INTERNAL_TOOLS.has(tool) || INTERNAL_TOOLS.has(title)
    if (tool === 'exec' || title === 'exec') {
        const command = typeof args.command === 'string' ? args.command.trim() : ''
        const [verb, name] = command.split(/\s+/, 2)
        const target = name || verb || 'PostHog'
        const context = typeof args.context === 'string' ? sentence(args.context) : ''
        const fallback =
            verb === 'info' ? `Look up ${target}` : verb === 'search' ? `Search ${target}` : `Run ${target}`
        return { label: context || fallback, detail: target, internal }
    }
    if (tool === 'Skill') {
        const skill = typeof args.skill === 'string' ? args.skill : title.replace(/^Skill:\s*/, '')
        return {
            label: skill && skill !== 'Skill' ? `Use the ${skill} skill` : 'Use a skill',
            detail: 'skill',
            internal,
        }
    }
    if (typeof args.description === 'string' && args.description.trim()) {
        return { label: sentence(args.description), detail: tool, internal }
    }
    return { label: sentence(title || tool) || 'Tool call', detail: title && title !== tool ? tool : '', internal }
}

export function applyToolUpdate(steps: Map<string, RunStep>, update: Record<string, unknown>): void {
    const id = update.toolCallId
    if (typeof id !== 'string') {
        return
    }
    const prior = steps.get(id)
    const title = (typeof update.title === 'string' && update.title) || prior?.title || ''
    const tool = toolName(title, update._meta) || prior?.tool || title
    const input =
        update.rawInput && typeof update.rawInput === 'object' && Object.keys(update.rawInput).length
            ? update.rawInput
            : prior?.input
    steps.set(id, {
        id,
        title,
        tool: prior?.tool && prior.tool !== prior.title ? prior.tool : tool,
        status: typeof update.status === 'string' ? update.status : prior?.status,
        input,
        output: update.rawOutput ?? prior?.output,
        ...describeStep(title, prior?.tool && prior.tool !== prior.title ? prior.tool : tool, input),
    })
}

export type WorkItem = { kind: 'thought'; id: string; text: string } | { kind: 'step'; id: string }

export interface TurnWork {
    items: WorkItem[]
    steps: Map<string, RunStep>
}

export function emptyWork(): TurnWork {
    return { items: [], steps: new Map() }
}

export function foldWork(work: TurnWork, update: Record<string, unknown> | undefined): TurnWork {
    if (!update) {
        return work
    }
    if (update.sessionUpdate === 'agent_thought_chunk') {
        const content = update.content as { text?: unknown } | undefined
        if (typeof content?.text !== 'string') {
            return work
        }
        const last = work.items.at(-1)
        const items: WorkItem[] =
            last?.kind === 'thought'
                ? [...work.items.slice(0, -1), { ...last, text: last.text + content.text }]
                : [...work.items, { kind: 'thought', id: `thought-${work.items.length}`, text: content.text }]
        return { ...work, items }
    }
    if (
        typeof update.toolCallId !== 'string' ||
        !['tool_call', 'tool_call_update'].includes(update.sessionUpdate as string)
    ) {
        return work
    }
    const id = update.toolCallId
    const steps = new Map(work.steps)
    applyToolUpdate(steps, update)
    const items: WorkItem[] = work.items.some((item) => item.kind === 'step' && item.id === id)
        ? work.items
        : [...work.items, { kind: 'step', id }]
    return { items, steps }
}

export function stoppedWork(work: TurnWork): TurnWork {
    const last = work.items.findLast((item) => item.kind === 'step')?.id
    const steps = new Map(work.steps)
    for (const [id, step] of steps) {
        if (step.status !== 'completed' && (step.status !== 'failed' || id === last)) {
            steps.set(id, { ...step, status: 'cancelled' })
        }
    }
    return { ...work, steps }
}

export function readRunWork(logs: string): TurnWork {
    let work = emptyWork()
    for (const line of logs.split('\n')) {
        if (!line) {
            continue
        }
        try {
            work = foldWork(work, JSON.parse(line)?.notification?.params?.update)
        } catch {
            continue
        }
    }
    return work
}

export interface RunMessage {
    fromUser: boolean
    text: string
}

export function readRunLog(logs: string): { messages: RunMessage[]; steps: RunStep[] } {
    const messages: RunMessage[] = []
    const steps = new Map<string, RunStep>()
    const add = (fromUser: boolean, text: string): void => {
        const last = messages.at(-1)
        if (last && !fromUser && !last.fromUser) {
            last.text += text
        } else {
            messages.push({ fromUser, text })
        }
    }
    for (const line of logs.split('\n')) {
        if (!line) {
            continue
        }
        try {
            const { notification } = JSON.parse(line)
            const update = notification?.params?.update
            if (update?.sessionUpdate === 'agent_message_chunk' && typeof update.content?.text === 'string') {
                add(false, update.content.text)
            } else if (
                notification?.method === '_posthog/user_message' &&
                typeof notification.params?.content === 'string'
            ) {
                add(true, notification.params.content)
            } else if (update?.toolCallId && ['tool_call', 'tool_call_update'].includes(update.sessionUpdate)) {
                applyToolUpdate(steps, update)
            }
        } catch {
            continue
        }
    }
    return { messages, steps: [...steps.values()] }
}
