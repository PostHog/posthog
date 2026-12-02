import api from 'lib/api'

export interface HogSnapshot {
    revision: number
    state: {
        topic: { id: string; name: string; mission: string; icon?: { hedgehog: string } | null }
        archived: boolean
        deleted: boolean
        threads: {
            id: string
            state: unknown
            messages: {
                id: string
                author: string
                text: string
                origin: { connection: string } | null
                producer: unknown
            }[]
            outcomes: ({ Reply?: { to: unknown; text: string } } | string)[]
        }[]
    }
}

export function conversation(
    snapshot: HogSnapshot
): { id: string; author: string; text: string; fromUser: boolean; waiting: boolean }[] {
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
            text,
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
        if (thread.state === 'Sorting' && messages.length === thread.messages.length) {
            messages[messages.length - 1].waiting = true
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
