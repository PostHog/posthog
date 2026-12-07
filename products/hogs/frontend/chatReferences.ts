import { stripMarkdown } from 'lib/utils/markdown'

import type { HogActivityApi, HogSnapshotApi, HogTaskApi, HogTopicStateApi } from './generated/api.schemas'
import { type HogSection, sectionItems } from './hogSections'
import type { conversation } from './replica'

export interface ChatReference {
    label?: string
    fullText?: string
    text: string
    section?: HogSection
    item?: string
    task?: HogTaskApi
}

function withoutFinalPeriod(text: string): string {
    return text.trim().replace(/\.([”"]?)$/, '$1')
}

function cutText(text: string): string | undefined {
    return text.endsWith('…')
        ? text
              .slice(0, -1)
              .replace(/^[“"]/, '')
              .trimEnd()
        : undefined
}

function unquoted(text: string): string {
    return /^[“"](.*)[”"]$/s.exec(text)?.[1].trim() ?? text
}

const SYSTEM_CHANGES: [RegExp, string, Parameters<typeof sectionItems>[1]][] = [
    [/^Added the goal\s+(.+)$/s, 'Goal added', 'mission'],
    [/^Learned\s+(.+)$/s, 'Fact learned', 'facts'],
    [/^Removed the fact\s+(.+)$/s, 'Fact removed', 'facts'],
    [/^Added the rule\s+(.+)$/s, 'Rule added', 'rules'],
    [/^Removed the rule\s+(.+)$/s, 'Rule removed', 'rules'],
    [/^Set up the Scout\s+(.+)$/s, 'Scout set up', 'routines'],
    [/^Linked the routine\s+(.+)$/s, 'Routine linked', 'routines'],
    [/^Linked\s+([“"].+)$/s, 'Source linked', 'sources'],
]

export function isChangeNotice(text: string): boolean {
    return SYSTEM_CHANGES.some(([pattern]) => pattern.test(text.trim()))
}

export function systemReference(
    state: HogTopicStateApi,
    text: string,
    change?: HogActivityApi['change']
): ChatReference {
    if (change) {
        return { label: 'Mission set', text: withoutFinalPeriod(change.mission), section: 'mission' }
    }
    const line = text.trim()
    for (const [pattern, label, section] of SYSTEM_CHANGES) {
        const match = pattern.exec(line)
        if (match) {
            const subject = withoutFinalPeriod(match[1])
            const cut = cutText(subject)
            const whole = withoutFinalPeriod(unquoted(subject))
            const item = sectionItems(state, section).find((row) =>
                cut ? row.label.startsWith(cut) : row.label === whole || withoutFinalPeriod(row.label) === whole
            )
            const shown = cut ? (item ? withoutFinalPeriod(item.label) : `${cut}…`) : whole
            return { label, text: shown, section, item: item?.id }
        }
    }
    return { text: line }
}

function plainLine(text: string): string {
    return text.split(/\s+/).join(' ').trim()
}

function announces(notice: string, activity: string): boolean {
    return notice === activity || (notice.endsWith('…') && activity.startsWith(notice.slice(0, -1)))
}

export function chatReferences(
    snapshot: HogSnapshotApi,
    messages: ReturnType<typeof conversation>
): Map<string, ChatReference[]> {
    const references = new Map<string, ChatReference[]>()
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
    function add(id: string, value: ChatReference): void {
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
    const notices = messages.filter((message) => message.system)
    const noticeIds = new Set(notices.flatMap(({ change }) => (change ? [change.id] : [])))
    const noticeLines = notices.filter(({ change }) => !change).map(({ text }) => plainLine(text))
    let i = 0
    let start = -Infinity
    const turns = messages.filter(
        (message) => message.fromUser || (message.replyThread && !message.background && !message.system)
    )
    for (const [index, msg] of turns.entries()) {
        if (msg.fromUser) {
            start = msg.at ? Date.parse(msg.at) : -Infinity
            continue
        }
        const next = turns[index + 1]
        if (next && !next.fromUser) {
            continue
        }
        const position = messages.indexOf(msg)
        const interruption = messages.slice(position + 1).find((message) => message.thread !== msg.thread)
        const end = Math.min(
            next?.at ? Date.parse(next.at) : Infinity,
            interruption?.at ? Date.parse(interruption.at) : Infinity
        )
        while (i < activities.length && Date.parse(activities[i].at) < end) {
            const activity = activities[i++]
            const { change } = activity
            if (Date.parse(activity.at) <= start) {
                continue
            }
            if (change) {
                if (activity.actor === 'Agent' && !noticeIds.has(change.id)) {
                    add(msg.id, systemReference(state, activity.text, change))
                }
                continue
            }
            const line = plainLine(activity.text)
            if (noticeLines.some((notice) => announces(notice, line))) {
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
            const created = /^(Added the goal|Added the rule|Learned)\s+(.+)$/is.exec(activity.text)
            const description = created ? unquoted(withoutFinalPeriod(created[2])) : withoutFinalPeriod(activity.text)
            const fullText = withoutFinalPeriod(stripMarkdown(description).replace(/\s+/g, ' '))
            const label = created
                ? (
                      {
                          'Added the goal': 'Goal added',
                          'Added the rule': 'Rule added',
                          Learned: 'Fact learned',
                      } as Record<string, string>
                  )[created[1]]
                : undefined
            const goal =
                created?.[1] === 'Added the goal' &&
                snapshot.state.topic.goals.find(
                    (g) => g.text === description || withoutFinalPeriod(stripMarkdown(g.text)) === fullText
                )
            const short = fullText.length > 78 ? fullText.slice(0, 76).replace(/\s+\S*$/, '') + '…' : fullText
            add(msg.id, {
                text: short,
                label,
                fullText: short === fullText ? undefined : fullText,
                section,
                item: goal ? goal.id : item,
            })
        }
    }
    return references
}
