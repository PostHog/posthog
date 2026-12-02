import api from 'lib/api'

export interface HogSnapshot {
    revision: number
    state: {
        topic: { id: string; name: string; mission: string; icon?: { hedgehog: string } | null }
        archived: boolean
        deleted: boolean
        tasks?: {
            id: string
            assignment?: string | null
            from_thread?: string | null
            column: string
            action?: unknown
            input_question?: string | null
            result?: string | null
        }[]
        threads: {
            id: string
            state: unknown
            sort_retry?: unknown
            messages: {
                id: string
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

export function conversation(
    snapshot: HogSnapshot
): { id: string; author: string; text: string; fromUser: boolean; waiting: boolean }[] {
    const tasks = new Map(snapshot.state.tasks?.map((task) => [task.id, task]))
    return snapshot.state.threads.flatMap((thread) => {
        const first = thread.messages[0]
        if (
            first?.id !== thread.id ||
            !(first.origin ? first.origin.connection === 'user' : first.producer === 'User')
        ) {
            return []
        }
        const messages = thread.messages.map(({ id, author, text, producer }) => ({
            id,
            author,
            text: producer === 'User' ? sentText(text) : text,
            fromUser: producer === 'User',
            waiting: false,
        }))
        for (const [index, outcome] of thread.outcomes.entries()) {
            const reply = typeof outcome === 'object' && outcome.Reply
            if (reply && reply.to === 'User') {
                messages.push({
                    id: `${thread.id}-reply-${index}`,
                    author: snapshot.state.topic.name,
                    text: reply.text,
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
}

export interface CommandEnvelope {
    id: string
    topic: string
    command:
        | { kind: 'CreateTopic'; name: string; mission: string }
        | { kind: 'Chat'; text: string; message_id: string; task_id: string }
}

export function replicaUrl(project: number): string {
    return `api/projects/${project}/meep/v1`
}

export async function submitCommand(project: number, envelope: CommandEnvelope): Promise<void> {
    const { results } = await api.create<{ results: { id: string; status: string; reason?: string }[] }>(
        `${replicaUrl(project)}/commands/`,
        { commands: [envelope] }
    )
    const receipt = results.find((result) => result.id === envelope.id)
    if (receipt?.status !== 'applied') {
        throw new Error(receipt?.reason || 'Meep could not save this change.')
    }
}
