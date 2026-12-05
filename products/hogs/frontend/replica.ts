import api from 'lib/api'
import { ApiError } from 'lib/api-error'

export interface HogLive {
    threads: string[]
    tasks: string[]
}

export interface HogSnapshot {
    revision: number
    live?: HogLive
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
            outcomes: ({ Reply?: { to: unknown; text: string; at?: string; run?: string }; Task?: string } | string)[]
        }[]
    }
}

export function messageParts(text: string): { body: string; context: string } {
    const start = /(?:^|\n\n)(?=File · |About the )/.exec(text)
    return start
        ? { body: text.slice(0, start.index).trim(), context: text.slice(start.index).replace(/^\n\n/, '') }
        : { body: text, context: '' }
}

export function joinedMessage(parts: { body: string; context: string }[]): string {
    return [...parts.map((part) => part.body), ...parts.map((part) => part.context)].filter(Boolean).join('\n\n')
}

export function sentText(text: string): string {
    const { body, context } = messageParts(text)
    if (!context) {
        return text
    }
    const labels = context.split('\n').flatMap((line) => {
        if (line.startsWith('File · ')) {
            const metadata = line.lastIndexOf(' (')
            return [metadata < 0 ? line : line.slice(0, metadata)]
        }
        const reference = /^About the (.+?) "([^"]*)"/.exec(line)
        return reference ? [`About the ${reference[1]} “${reference[2]}”`] : []
    })
    return labels.length ? [body, ...labels].filter(Boolean).join('\n\n') : text
}

interface ConversationMessage {
    id: string
    author: string
    text: string
    fromUser: boolean
    waiting: boolean
    at?: string
    replyThread?: string
    run?: string
    thread?: string
}

interface TimedMessage {
    at: number
    message: ConversationMessage
}

function timeOf(value: string | undefined): number {
    const time = value ? Date.parse(value) : NaN
    return Number.isFinite(time) ? time : 0
}

function inThreadOrder(entries: { time?: string; message: ConversationMessage }[], start: number): TimedMessage[] {
    let at = start
    return entries.map(({ time, message }) => {
        at = Math.max(at, timeOf(time))
        return { at, message }
    })
}

export function conversation(snapshot: HogSnapshot): ConversationMessage[] {
    const tasks = new Map(snapshot.state.tasks?.map((task) => [task.id, task]))
    const live = liveRuns(snapshot)
    const timed: TimedMessage[] = snapshot.state.threads.flatMap((thread) => {
        const first = thread.messages[0]
        if (
            first?.id !== thread.id ||
            !(first.origin ? first.origin.connection === 'user' : first.producer === 'User')
        ) {
            return []
        }
        const entries: { time?: string; message: ConversationMessage }[] = thread.messages.map(
            ({ id, author, text, producer, origin, at }) => ({
                time: at,
                message: {
                    id,
                    author,
                    text: producer === 'User' ? sentText(text) : text,
                    fromUser: origin ? origin.connection === 'user' : producer === 'User',
                    at,
                    waiting: false,
                    thread: thread.id,
                },
            })
        )
        for (const [index, outcome] of thread.outcomes.entries()) {
            const reply = typeof outcome === 'object' && outcome.Reply
            if (reply && reply.to === 'User') {
                entries.push({
                    time: reply.at,
                    message: {
                        id: `${thread.id}-reply-${index}`,
                        author: snapshot.state.topic.name,
                        text: reply.text,
                        at: reply.at ?? thread.updated_at,
                        replyThread: thread.id,
                        run: reply.run,
                        thread: thread.id,
                        fromUser: false,
                        waiting: false,
                    },
                })
            }
        }
        const linked = thread.outcomes.flatMap((outcome) => {
            const task = typeof outcome === 'object' && outcome.Task ? tasks.get(outcome.Task) : undefined
            return task?.assignment === 'ChatAnswer' && task.from_thread === thread.id ? [task] : []
        })
        if (entries.length === thread.messages.length) {
            const task = linked.find((candidate) => candidate.column === 'NeedsYou')
            if (task && (task.input_question || !task.action)) {
                entries.push({
                    time: task.updated_at,
                    message: {
                        id: `${thread.id}-status-${task.id}`,
                        author: snapshot.state.topic.name,
                        at: task.updated_at,
                        text: task.input_question ?? retryText(task.result ?? 'The Hog could not finish this reply.'),
                        fromUser: false,
                        waiting: false,
                        thread: thread.id,
                    },
                })
            }
        }
        entries[entries.length - 1].message.waiting =
            live.threads.has(thread.id) || linked.some((task) => live.tasks.has(task.id))
        return inThreadOrder(entries, timeOf(first.at ?? thread.updated_at))
    })
    for (const task of tasks.values()) {
        if (typeof task.added_by === 'object' && task.added_by?.Routine && !task.assignment && task.column === 'Done') {
            const result = task.result?.split('\n').find((line) => line.trim())
            timed.push({
                at: timeOf(task.updated_at),
                message: {
                    id: task.id,
                    author: snapshot.state.topic.name,
                    at: task.updated_at,
                    text: `${task.title || 'Routine'} ran${result ? ' · ' + result : ''}`,
                    fromUser: false,
                    waiting: false,
                },
            })
        }
    }
    for (const run of snapshot.state.routine_report_runs ?? []) {
        const routine = snapshot.state.topic.routines?.find((item) => item.id === run.routine)
        const count = run.threads.length
        timed.push({
            at: timeOf(run.at),
            message: {
                id: run.event,
                at: run.at,
                author: snapshot.state.topic.name,
                text: `${routine?.name || run.routine} ran · ${count ? count + (count === 1 ? ' report' : ' reports') : 'nothing new'}`,
                fromUser: false,
                waiting: false,
            },
        })
    }
    return timed.sort((a, b) => a.at - b.at).map((entry) => entry.message)
}

export function liveRuns(snapshot: HogSnapshot): { threads: ReadonlySet<string>; tasks: ReadonlySet<string> } {
    return { threads: new Set(snapshot.live?.threads), tasks: new Set(snapshot.live?.tasks) }
}

export function chatRunning(snapshot: HogSnapshot): boolean {
    return Boolean(snapshot.live?.threads.length)
}

function retryText(reason: string): string {
    return reason.trim().endsWith(' again.') ? reason : `${reason} Send your message again to retry.`
}

export function hogWorking(snapshot: HogSnapshot): boolean {
    return Boolean(snapshot.live?.threads.length || snapshot.live?.tasks.length)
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
        throw new HogNotice(receipt?.reason || 'Could not save this change. Try again.')
    }
}

export class HogNotice extends Error {}

export function failureMessage(failure: unknown, fallback: string): string {
    if (failure instanceof HogNotice) {
        return failure.message
    }
    const status = failure instanceof ApiError ? failure.status : undefined
    const detail = failure instanceof ApiError ? failure.detail : null
    return status !== undefined && status >= 400 && status < 500 && detail ? detail : fallback
}
