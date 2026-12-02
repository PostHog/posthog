import type { ChatTask } from './HogChatTasks'
import { type HogSection } from './hogSections'
import { type conversation, type HogSnapshot } from './replica'

interface Reference {
    text: string
    section?: HogSection
    item?: string
    task?: ChatTask
}

export function chatReferences(
    snapshot: HogSnapshot,
    messages: ReturnType<typeof conversation>
): Map<string, Reference[]> {
    const references = new Map<string, Reference[]>()
    const { state } = snapshot
    const threadIds = new Set(messages.filter((message) => message.fromUser).map((message) => message.id))
    const taskThreads = new Map<string, string>()
    for (const thread of state.threads.filter((thread) => threadIds.has(thread.id))) {
        for (const outcome of thread.outcomes) {
            if (typeof outcome === 'object' && outcome.Task) {
                taskThreads.set(outcome.Task, thread.id)
            }
        }
    }
    function add(id: string, value: Reference): void {
        const previous = references.get(id)
        if (previous) {
            previous.push(value)
        } else {
            references.set(id, [value])
        }
    }
    const grouped = new Set<string>()
    for (const task of state.tasks ?? []) {
        const thread = task.from_thread && threadIds.has(task.from_thread) ? task.from_thread : taskThreads.get(task.id)
        if (thread) {
            grouped.add(task.id)
            if (task.assignment !== 'ChatAnswer' && task.title) {
                add(thread, { text: task.title, section: 'tasks', item: task.id, task })
            }
        }
    }
    const activities = [...(state.activity ?? [])].sort((a, b) => Date.parse(a.at) - Date.parse(b.at))
    let i = 0
    let start = -Infinity
    const turns = messages.filter((message) => message.fromUser || message.replyThread)
    for (const [index, msg] of turns.entries()) {
        if (msg.fromUser) {
            start = msg.at ? Date.parse(msg.at) : -Infinity
            continue
        }
        const next = turns[index + 1]
        if (next && !next.fromUser) {
            continue
        }
        const end = next?.at ? Date.parse(next.at) : Infinity
        while (i < activities.length && Date.parse(activities[i].at) < end) {
            const activity = activities[i++]
            if (Date.parse(activity.at) <= start) {
                continue
            }
            const subject = activity.subject
            const [kind, item] = typeof subject === 'string' ? [subject, undefined] : (Object.entries(subject)[0] ?? [])
            if (
                activity.actor !== 'Agent' &&
                kind !== 'Rule' &&
                kind !== 'Fact' &&
                !(kind === 'Topic' && activity.text.startsWith('Added the goal'))
            ) {
                continue
            }
            if (
                kind === 'Task' &&
                item &&
                (grouped.has(item) || /^(Started work|Updated progress)/.test(activity.text))
            ) {
                continue
            }
            if (kind === 'Thread' && item && (threadIds.has(item) || state.archived_threads?.includes(item))) {
                continue
            }
            const sections: Record<string, HogSection> = {
                Task: 'tasks',
                Fact: 'facts',
                Rule: 'rules',
                Routine: 'routines',
                Thread: 'inbox',
            }
            const section =
                kind === 'Topic'
                    ? /mission|goal|progress/i.test(activity.text)
                        ? 'mission'
                        : /source|link/i.test(activity.text)
                          ? 'sources'
                          : undefined
                    : sections[kind]
            add(msg.id, { text: activity.text, section, item })
        }
    }
    return references
}
