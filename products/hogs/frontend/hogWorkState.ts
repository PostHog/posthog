import { useValues } from 'kea'
import { useCallback } from 'react'

import api from 'lib/api'

import { hogsLogic } from './hogsLogic'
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
    activity?: { at: string; text: string; delivery?: string; subject?: Variant }[]
}
export function useWorkState(project: number, hog: string): WorkState | undefined {
    const { hogs } = useValues(hogsLogic({ project }))
    return hogs?.[hog]?.state as WorkState | undefined
}
export function variantName(value?: Variant): string {
    return typeof value === 'string' ? value : (Object.keys(value ?? {})[0] ?? '')
}
export function visibleTask(task: WorkTask): boolean {
    return task.assignment !== 'ChatAnswer' && !(variantName(task.added_by) === 'Routine' && !task.assignment)
}
const attentionKinds = ['Failed runs', 'Questions', 'Approvals', 'Assigned to you'] as const
type NeedsKind = (typeof attentionKinds)[number]

export function groupedReviews(tasks: WorkTask[]): { kind: NeedsKind; title: string; tasks: WorkTask[] }[] {
    const groups = new Map<string, { kind: NeedsKind; title: string; tasks: WorkTask[] }>()
    for (const task of tasks
        .filter((t) => t.column === 'NeedsYou' && (t.assignment !== 'ChatAnswer' || !!t.action))
        .sort((a, b) => b.updated_at.localeCompare(a.updated_at))) {
        const kind = task.input_question
            ? 'Questions'
            : task.action || task.review_before_start
              ? 'Approvals'
              : task.assignment !== 'Human' && task.result
                ? 'Failed runs'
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
export function useWorkRead<T>(url: string): { data?: T; error?: string; reload: () => void } {
    const resource = useHogsResource(useCallback((signal: AbortSignal) => api.get<T>(url, { signal }), [url]))
    return { data: resource.value, error: resource.error, reload: resource.retry }
}
