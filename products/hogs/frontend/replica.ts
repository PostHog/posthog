import { ApiError } from 'lib/api-error'

import { isChangeNotice } from './chatReferences'
import { hogsV1Commands } from './generated/api'
import type {
    HogActivityApi,
    HogCommandEnvelopeApi,
    HogNeedApi,
    HogNeedClosureApi,
    HogSnapshotApi,
    HogThreadApi,
} from './generated/api.schemas'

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

export interface ConversationMessage {
    id: string
    author: string
    text: string
    fromUser: boolean
    waiting: boolean
    at?: string
    replyThread?: string
    run?: string
    steps?: number
    workSeconds?: number
    thread?: string
    system?: boolean
    change?: HogActivityApi['change']
    proposal?: string
    background?: boolean
    need?: HogNeedApi
    needReceipt?: boolean
}

interface TimedMessage {
    at: number
    message: ConversationMessage
}

function timeOf(value: string | undefined): number {
    const time = value ? Date.parse(value) : NaN
    return Number.isFinite(time) ? time : 0
}

type ThreadEntry = { time?: string; message: ConversationMessage }

function changesAfterReply(entries: ThreadEntry[]): ThreadEntry[] {
    const isReply = ({ message }: ThreadEntry): boolean => Boolean(message.replyThread && !message.system)
    const last = entries.findLastIndex(isReply)
    const held: ThreadEntry[] = []
    const ordered: ThreadEntry[] = []
    for (const [index, entry] of entries.entries()) {
        const { message } = entry
        if (
            index < last &&
            message.system &&
            !message.needReceipt &&
            (message.change || isChangeNotice(message.text))
        ) {
            held.push(entry)
            continue
        }
        ordered.push(entry)
        if (isReply(entry)) {
            ordered.push(...held.splice(0))
        }
    }
    return ordered
}

function afterSourceTurn(snapshot: HogSnapshotApi, timed: TimedMessage[]): TimedMessage[] {
    const ends = new Map<string, number>()
    for (const { at, message } of timed) {
        if (message.thread && !message.background) {
            ends.set(message.thread, Math.max(ends.get(message.thread) ?? 0, at))
        }
    }
    const sources = new Map(
        snapshot.state.threads.flatMap((thread) =>
            thread.need?.source && ends.has(thread.need.source) && thread.id !== thread.need.source
                ? [[thread.id, ends.get(thread.need.source)!] as const]
                : []
        )
    )
    return timed.map((entry) => {
        const end = entry.message.background && entry.message.thread ? sources.get(entry.message.thread) : undefined
        return end !== undefined && entry.at <= end ? { ...entry, at: end + 1 } : entry
    })
}

function inThreadOrder(entries: ThreadEntry[], start: number): TimedMessage[] {
    let at = start
    return entries.map(({ time, message }) => {
        at = Math.max(at, timeOf(time))
        return { at, message }
    })
}

export function proposalInThread(thread: HogThreadApi): string | undefined {
    if (thread.need?.kind === 'proposal') {
        return thread.need.source
    }
    if (typeof thread.state !== 'object') {
        return undefined
    }
    return thread.state.NeedsYou?.suggestions.flatMap((item) =>
        typeof item === 'object' && item.GoalProposal ? [item.GoalProposal] : []
    )[0]
}

export function conversation(snapshot: HogSnapshotApi): ConversationMessage[] {
    const tasks = new Map(snapshot.state.tasks?.map((task) => [task.id, task]))
    const live = liveRuns(snapshot)
    const timed: TimedMessage[] = snapshot.state.threads.flatMap((thread) => {
        const first = thread.messages[0]
        const background = thread.key.startsWith('chat-event:') || thread.key.startsWith('goal-research:')
        if (
            !background &&
            (first?.id !== thread.id ||
                !(first.origin ? first.origin.connection === 'user' : first.producer === 'User'))
        ) {
            return []
        }
        const entries: ThreadEntry[] = thread.messages.map(({ id, author, text, producer, origin, at }) => ({
            time: at,
            message: {
                id,
                author,
                text: producer === 'User' ? sentText(text) : text,
                fromUser: origin ? origin.connection === 'user' : producer === 'User',
                at,
                waiting: false,
                thread: thread.id,
                background: background || undefined,
            },
        }))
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
                        steps: reply.steps_count,
                        workSeconds: reply.work_duration_seconds,
                        system: reply.system,
                        change: reply.change,
                        proposal: index === 0 ? proposalInThread(thread) : undefined,
                        need: index === 0 ? thread.need : undefined,
                        needReceipt: index > 0 && !!thread.need && !!reply.system,
                        thread: thread.id,
                        background: background || undefined,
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
        if (entries.length) {
            entries[entries.length - 1].message.waiting =
                live.threads.has(thread.id) || linked.some((task) => live.tasks.has(task.id))
        }
        return inThreadOrder(changesAfterReply(entries), timeOf(first?.at ?? thread.created_at))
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
    return afterSourceTurn(snapshot, timed)
        .sort((a, b) => a.at - b.at)
        .map((entry) => entry.message)
}

export function liveRuns(snapshot: HogSnapshotApi): { threads: ReadonlySet<string>; tasks: ReadonlySet<string> } {
    return { threads: new Set(snapshot.live?.threads), tasks: new Set(snapshot.live?.tasks) }
}

export function chatRunning(snapshot: HogSnapshotApi): boolean {
    return Boolean(snapshot.live?.threads.length)
}

function retryText(reason: string): string {
    return reason.trim().endsWith(' again.') ? reason : `${reason} Send your message again to retry.`
}

export function hogWorking(snapshot: HogSnapshotApi): boolean {
    return Boolean(snapshot.live?.threads.length || snapshot.live?.tasks.length || snapshot.live?.scouts?.length)
}

export async function submitCommand(project: number, envelope: HogCommandEnvelopeApi, steer = false): Promise<void> {
    const { results } = await hogsV1Commands(String(project), {
        commands: [steer ? { ...envelope, steer } : envelope],
    })
    const receipt = results.find((result) => result.id === envelope.id)
    if (receipt?.status === 'closed' && receipt.closure) {
        throw new HogClosedRequest(receipt.closure)
    }
    if (receipt?.status !== 'applied') {
        throw new HogNotice(receipt?.reason || 'Could not save this change. Try again.')
    }
}

export class HogNotice extends Error {}

export class HogClosedRequest extends HogNotice {
    constructor(readonly closure: HogNeedClosureApi) {
        super(closure.reason)
    }
}

export function failureMessage(failure: unknown, fallback: string): string {
    if (failure instanceof HogNotice) {
        return failure.message
    }
    const status = failure instanceof ApiError ? failure.status : undefined
    const detail = failure instanceof ApiError ? failure.detail : null
    return status !== undefined && status >= 400 && status < 500 && detail ? detail : fallback
}
