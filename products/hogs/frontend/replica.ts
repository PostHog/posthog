import api from 'lib/api'

export interface HogSnapshot {
    revision: number
    state: {
        topic: {
            routines?: { id: string; name: string; enabled: boolean }[]
            id: string
            name: string
            mission: string
            icon?: { hedgehog: string; color?: string } | null
        }
        archived: boolean
        deleted: boolean
        tasks?: {
            id: string
            assignment?: string | null
            from_thread?: string | null
            column: string
            action?: { label: string } | null
            review_version?: number
            updated_at?: string
            worker?: string | null
            queued?: boolean
            review_before_start?: boolean
            created_at?: string
            title?: string
            added_by?: string | { Routine?: string }
            input_question?: string | null
            result?: string | null
        }[]
        activity?: { at: string; actor: unknown; text: string; subject: string | Record<string, string> }[]
        archived_threads?: string[]
        routine_report_runs?: { routine: string; event: string; at: string; threads: string[] }[]
        threads: {
            id: string
            state: unknown
            updated_at?: string
            sort_retry?: unknown
            messages: {
                id: string
                at?: string
                author: string
                text: string
                origin: { connection: string } | null
                producer: unknown
            }[]
            outcomes: ({ Reply?: { to: unknown; text: string }; Task?: string } | string)[]
        }[]
    }
}

function sentText(text: string): string {
    const start = /(?:^|\n\n)(?=File · |About the )/.exec(text)
    if (!start) {
        return text
    }
    const labels = text
        .slice(start.index)
        .split('\n')
        .flatMap((line) => {
            if (line.startsWith('File · ')) {
                const metadata = line.lastIndexOf(' (')
                return [metadata < 0 ? line : line.slice(0, metadata)]
            }
            const reference = /^About the (.+?) "([^"]*)"/.exec(line)
            return reference ? [`About the ${reference[1]} “${reference[2]}”`] : []
        })
    return labels.length ? [text.slice(0, start.index).trim(), ...labels].filter(Boolean).join('\n\n') : text
}

interface ConversationMessage {
    id: string
    author: string
    text: string
    fromUser: boolean
    waiting: boolean
    at?: string
    replyThread?: string
    thread?: string
}

export function conversation(snapshot: HogSnapshot): ConversationMessage[] {
    const tasks = new Map(snapshot.state.tasks?.map((task) => [task.id, task]))
    const messages = snapshot.state.threads.flatMap((thread) => {
        const first = thread.messages[0]
        if (
            first?.id !== thread.id ||
            !(first.origin ? first.origin.connection === 'user' : first.producer === 'User')
        ) {
            return []
        }
        const messages: ConversationMessage[] = thread.messages.map(({ id, author, text, producer, origin, at }) => ({
            id,
            author,
            text: producer === 'User' ? sentText(text) : text,
            fromUser: origin ? origin.connection === 'user' : producer === 'User',
            at,
            waiting: false,
            thread: thread.id,
        }))
        for (const [index, outcome] of thread.outcomes.entries()) {
            const reply = typeof outcome === 'object' && outcome.Reply
            if (reply && reply.to === 'User') {
                messages.push({
                    id: `${thread.id}-reply-${index}`,
                    author: snapshot.state.topic.name,
                    text: reply.text,
                    at: thread.updated_at,
                    replyThread: thread.id,
                    fromUser: false,
                    waiting: false,
                })
            }
        }
        if (messages.length === thread.messages.length) {
            const linked = thread.outcomes.flatMap((outcome) => {
                const task = typeof outcome === 'object' && outcome.Task ? tasks.get(outcome.Task) : undefined
                return task?.assignment === 'ChatAnswer' && task.from_thread === thread.id ? [task] : []
            })
            messages[messages.length - 1].waiting =
                (thread.state === 'Sorting' && !thread.sort_retry) ||
                linked.some((task) => task.column === 'Todo' || task.column === 'InProgress')
            const task = linked.find((candidate) => candidate.column === 'NeedsYou')
            if (task && (task.input_question || !task.action)) {
                messages.push({
                    id: `${thread.id}-status-${task.id}`,
                    author: snapshot.state.topic.name,
                    at: task.updated_at,
                    text:
                        task.input_question ??
                        `${task.result ?? 'Something went wrong.'} Send your message again to retry.`,
                    fromUser: false,
                    waiting: false,
                })
            }
        }
        return messages
    })
    for (const task of tasks.values()) {
        if (typeof task.added_by === 'object' && task.added_by?.Routine && !task.assignment && task.column === 'Done') {
            const result = task.result?.split('\n').find((line) => line.trim())
            messages.push({
                id: task.id,
                author: snapshot.state.topic.name,
                at: task.updated_at,
                text: `${task.title || 'Routine'} ran${result ? ' · ' + result : ''}`,
                fromUser: false,
                waiting: false,
            })
        }
    }
    for (const run of snapshot.state.routine_report_runs ?? []) {
        const routine = snapshot.state.topic.routines?.find((item) => item.id === run.routine)
        const count = run.threads.length
        messages.push({
            id: run.event,
            at: run.at,
            author: snapshot.state.topic.name,
            text: `${routine?.name || run.routine} ran · ${count ? count + (count === 1 ? ' report' : ' reports') : 'nothing new'}`,
            fromUser: false,
            waiting: false,
        })
    }
    return messages.sort((a, b) => (a.at ? Date.parse(a.at) : 0) - (b.at ? Date.parse(b.at) : 0))
}

export interface CommandEnvelope {
    id: string
    topic: string
    command: { kind: string; [field: string]: unknown }
}

export function replicaUrl(project: number): string {
    return `api/projects/${project}/hogs/v1`
}

export async function submitCommand(project: number, envelope: CommandEnvelope, steer = false): Promise<void> {
    const { results } = await api.create<{ results: { id: string; status: string; reason?: string }[] }>(
        `${replicaUrl(project)}/commands/`,
        { commands: [steer ? { ...envelope, steer } : envelope] }
    )
    const receipt = results.find((result) => result.id === envelope.id)
    if (receipt?.status !== 'applied') {
        throw new Error(receipt?.reason || 'Could not save this change.')
    }
}
