import { useValues } from 'kea'
import { useCallback, useMemo } from 'react'

import api from 'lib/api'

import { hogsLogic } from './hogsLogic'
import { liveRuns } from './replica'
import { useHogsResource } from './useHogsResource'

export type { HogSectionProps as WorkProps } from './hogSections'

export const columns = { Todo: 'To do', InProgress: 'In progress', NeedsYou: 'Needs you', Done: 'Done' }
export type Column = keyof typeof columns
export type Variant = string | Record<string, unknown>
export interface WorkTask {
    id: string
    title: string
    added_by: Variant
    assignment?: Variant
    origin?: { label?: string; connection: string }
    model?: string
    created_at: string
    updated_at: string
    from_thread?: string
    queued: boolean
    column: Column
    instructions?: string
    input_question?: string
    result?: string
    draft?: string
    action?: { label: string; kind: string }
    files?: string[]
    suggestions?: string[]
    log: { text: string; at: string }[]
    review_version: number
    review_before_start: boolean
    parent?: string
}
export interface WorkThread {
    id: string
    subject: string
    summary: string
    outcomes?: Variant[]
    parent_task?: string
    source_material?: boolean
    updated_at: string
    unseen: boolean
    review_version: number
    state: string | { NeedsYou?: { reason: string; suggestions: Variant[] } }
    pending_questions?: { reason: string; summary: string; suggestions: Variant[] }[]
    report_sources?: {
        priority?: string
        impact?: string
        proposal?: string
        references: string[]
        evidence?: { description: string; source_id: string; at?: string; kind?: string }[]
        verdict?: { outcome: string; reason: string }
        external?: { id: string; url?: string; synced?: string }
    }
    messages: { id: string; author: string; text: string; producer: Variant; at?: string }[]
}
export interface Scout {
    id: string
    name: string
    enabled: boolean
    skill_name: string
    reports?: { id: string; title: string; summary: string; filed_at: string }[]
}
export interface Routine {
    id: string
    name: string
    backend: string
    trigger: string
    enabled: boolean
    external_id: string
    health: Variant
    uncertain_manual_run?: string
}
export interface WorkState {
    topic: { name: string; routines?: Routine[] }
    tasks?: WorkTask[]
    threads: WorkThread[]
    archived_threads?: string[]
    scouts?: Scout[]
    activity?: { at: string; text: string; actor?: Variant; delivery?: string; subject?: Variant }[]
    history?: { at?: string; kind: unknown }[]
}
export function useWorkState(project: number, hog: string): WorkState | undefined {
    const { hogs } = useValues(hogsLogic({ project }))
    return hogs?.[hog]?.state as WorkState | undefined
}
export function useLiveTasks(project: number, hog: string): ReadonlySet<string> {
    const { hogs } = useValues(hogsLogic({ project }))
    const snapshot = hogs?.[hog]
    return useMemo(() => (snapshot ? liveRuns(snapshot).tasks : new Set<string>()), [snapshot])
}
export function variantName(value?: Variant): string {
    return typeof value === 'string' ? value : (Object.keys(value ?? {})[0] ?? '')
}
export function visibleTask(task: WorkTask): boolean {
    return task.assignment !== 'ChatAnswer' && !(variantName(task.added_by) === 'Routine' && !task.assignment)
}
const attentionKinds = ['Failed runs', 'Questions', 'Approvals', 'Stopped runs', 'Assigned to you'] as const
type NeedsKind = (typeof attentionKinds)[number]

export type HeldOutcome = 'failed' | 'stopped' | 'waiting'

interface HeldTask {
    id: string
    column: string
    result?: string | null
    input_question?: string | null
    action?: unknown
}

function taskMove(kind: unknown): { task?: string; from?: string; to?: string } | undefined {
    return kind && typeof kind === 'object' && 'TaskMoved' in kind
        ? (kind as { TaskMoved?: { task?: string; from?: string; to?: string } }).TaskMoved
        : undefined
}

function movedTo(kind: unknown, task: string, column: Column): boolean {
    const moved = taskMove(kind)
    return moved?.task === task && moved.to === column
}

function lastTaskEntry(
    state: Pick<WorkState, 'activity'>,
    task: HeldTask
): NonNullable<WorkState['activity']>[number] | undefined {
    return state.activity?.findLast((event) => typeof event.subject === 'object' && event.subject?.Task === task.id)
}

export function movedByPerson(state: Pick<WorkState, 'activity' | 'history'>, task: HeldTask): boolean {
    const entry = lastTaskEntry(state, task)
    if (task.column !== 'NeedsYou' || entry?.actor !== 'User' || entry.text === task.result) {
        return false
    }
    return !!state.history?.some((h) => {
        const moved = taskMove(h.kind)
        return h.at === entry.at && moved?.task === task.id && moved.to === 'NeedsYou' && moved.from !== 'NeedsYou'
    })
}

export function heldOutcome(state: Pick<WorkState, 'activity' | 'history'>, task: HeldTask): HeldOutcome {
    if (task.column !== 'NeedsYou' || !task.result || task.input_question || task.action) {
        return 'waiting'
    }
    const entry = lastTaskEntry(state, task)
    const heldByRun =
        entry?.text === task.result &&
        !!state.history?.some((h) => h.at === entry.at && movedTo(h.kind, task.id, 'NeedsYou'))
    if (!heldByRun) {
        return 'waiting'
    }
    return entry.actor === 'Agent' ? 'failed' : entry.actor === 'User' ? 'stopped' : 'waiting'
}

export function groupedReviews(state: WorkState): { kind: NeedsKind; title: string; tasks: WorkTask[] }[] {
    const groups = new Map<string, { kind: NeedsKind; title: string; tasks: WorkTask[] }>()
    for (const task of (state.tasks ?? [])
        .filter((t) => t.column === 'NeedsYou' && (t.assignment !== 'ChatAnswer' || !!t.action))
        .sort((a, b) => b.updated_at.localeCompare(a.updated_at))) {
        const outcome = task.assignment !== 'Human' && !task.review_before_start ? heldOutcome(state, task) : 'waiting'
        const kind = task.input_question
            ? 'Questions'
            : task.action || task.review_before_start
              ? 'Approvals'
              : outcome === 'failed'
                ? 'Failed runs'
                : outcome === 'stopped'
                  ? 'Stopped runs'
                  : 'Assigned to you'
        const title = task.assignment === 'ChatAnswer' ? task.action?.label || task.title : task.title
        const key = kind + '-' + title.trim().toLowerCase()
        const group = groups.get(key)
        if (group) {
            group.tasks.push(task)
        } else {
            groups.set(key, { kind, title, tasks: [task] })
        }
    }
    return [...groups.values()].sort((a, b) => attentionKinds.indexOf(a.kind) - attentionKinds.indexOf(b.kind))
}
export function reviewThreads(state: WorkState): WorkThread[] {
    return state.threads.filter(
        (thread) =>
            typeof thread.state === 'object' && thread.state?.NeedsYou && !state.archived_threads?.includes(thread.id)
    )
}

export function selectedReviewThread(state: WorkState, id: string | null | undefined): WorkThread | undefined {
    return state.threads.find(
        (thread) => thread.id === id && typeof thread.state === 'object' && !!thread.state.NeedsYou
    )
}

export function unopenedScoutReports(state: WorkState): NonNullable<Scout['reports']> {
    const filed = new Set(state.threads.map((thread) => thread.report_sources?.external?.id))
    return (state.scouts ?? []).flatMap((scout) => scout.reports ?? []).filter((report) => !filed.has(report.id))
}

export function reportThreads(state: WorkState): WorkThread[] {
    return state.threads
        .filter((thread) => {
            if (!thread.report_sources || thread.source_material || state.archived_threads?.includes(thread.id)) {
                return false
            }
            const producer = variantName(thread.messages[0]?.producer)
            return (
                ['Routine', 'PostHogTask'].includes(producer) ||
                (producer === 'System' && !!thread.report_sources.external)
            )
        })
        .sort(
            (a, b) =>
                (a.report_sources?.priority ?? 'P2').localeCompare(b.report_sources?.priority ?? 'P2') ||
                b.updated_at.localeCompare(a.updated_at)
        )
}
export function useWorkRead<T>(url: string, key?: string): { data?: T; error?: string; reload: () => void } {
    const resource = useHogsResource(
        useCallback((signal: AbortSignal) => api.get<T>(url, { signal }), [url]),
        key
    )
    return { data: resource.value, error: resource.error, reload: resource.retry }
}
