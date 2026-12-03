import { stripMarkdown } from 'lib/utils/markdown'
import { urls } from 'scenes/urls'

import { groupedReviews, reportThreads, visibleTask, type WorkState } from './hogWorkState'
import type { HogSnapshot } from './replica'

export const sections = {
    needs: 'Needs you',
    tasks: 'Tasks',
    inbox: 'Inbox',
    files: 'Files',
    routines: 'Routines',
    mission: 'Mission and goals',
    facts: 'Facts',
    sources: 'Sources',
    rules: 'Rules',
} as const

export type HogSection = keyof typeof sections | 'chat'

export interface HogSectionProps {
    project: number
    hog: string
    item?: string
    onItem: (id: string | null) => void
}

export function hogUrl(hog: string, section: HogSection = 'chat', item?: string | null): string {
    const params = new URLSearchParams()
    if (section !== 'chat') {
        params.set('section', section)
    }
    if (item) {
        params.set('item', item)
    }
    return urls.hogsHog(hog) + (params.size ? `?${params}` : '')
}

export function hogPreview(snapshot: HogSnapshot): { text: string; at?: string } {
    const { state } = snapshot
    let at = ''
    let text = state.topic.mission
    const consider = (time: string | undefined, value: string | undefined): void => {
        if (time && time >= at && value?.trim()) {
            at = time
            text = value.trim().split('\n')[0]
        }
    }
    for (const thread of state.threads) {
        if (state.archived_threads?.includes(thread.id) || ('source_material' in thread && thread.source_material)) {
            continue
        }
        for (const message of thread.messages) {
            consider(message.at, message.text)
        }
        for (const outcome of thread.outcomes) {
            if (typeof outcome === 'object' && outcome.Reply?.to === 'User') {
                consider(thread.updated_at, outcome.Reply.text)
            }
        }
    }
    for (const task of state.tasks ?? []) {
        consider(task.updated_at, task.result ?? undefined)
    }
    return { text: stripMarkdown(text), at: at || undefined }
}

export interface Goal {
    id: string
    text: string
    progress?:
        | { Target: { current: number; target: number; unit: string } }
        | { Guardrail: { current: number; low: number; high: number; unit: string } }
        | null
}

export interface Fact {
    id: string
    text: string
    provenance: { author: string; via: string; at: string; thread?: string | null }
    superseded_by?: string | null
    invalidated_by?: string | null
    withdrawn_at?: string | null
}

export interface Rule {
    id: string
    text: string
    created_at: string
    from_task?: string | null
}

export interface HogContext extends Omit<WorkState, 'topic'> {
    topic: Omit<HogSnapshot['state']['topic'], 'routines'> &
        WorkState['topic'] & {
            goals?: Goal[]
            facts?: Fact[]
            rules?: Rule[]
            settings?: { check_facts: boolean; scout_feed?: string | null }
            context_sources?: { id: string; key: string; label: string }[]
        }
    removed_facts?: Record<string, Fact>
    removed_rules?: Record<string, [string, number, Rule]>
}

export function hogContext(snapshot: HogSnapshot): HogContext {
    return snapshot.state as HogSnapshot['state'] & HogContext
}

export function currentFacts(context: HogContext): Fact[] {
    return (context.topic.facts ?? []).filter(
        (fact) => !fact.withdrawn_at && !fact.superseded_by && !fact.invalidated_by
    )
}

interface SectionItem {
    id: string
    label: string
}

export function sectionItems(context: HogContext, section: keyof typeof sections): SectionItem[] {
    const { topic } = context
    const tasks = context.tasks ?? []
    switch (section) {
        case 'needs':
            return [
                ...groupedReviews(tasks).map((group) => ({ id: group.tasks[0].id, label: group.title })),
                ...context.threads
                    .filter(
                        (thread) =>
                            !context.archived_threads?.includes(thread.id) &&
                            typeof thread.state === 'object' &&
                            !!thread.state?.NeedsYou
                    )
                    .map((thread) => ({ id: thread.id, label: thread.subject || thread.summary })),
            ]
        case 'tasks':
            return tasks.filter(visibleTask).map((task) => ({ id: task.id, label: task.title }))
        case 'inbox':
            return [
                ...reportThreads(context).map((thread) => ({ id: thread.id, label: thread.subject || thread.summary })),
                ...(context.scouts ?? [])
                    .flatMap((s) => s.reports ?? [])
                    .filter((report) => !context.threads.some((t) => t.report_sources?.external?.id === report.id))
                    .map((r) => ({ id: r.id, label: r.title })),
            ]
        case 'files':
            return []
        case 'routines':
            return [
                ...(topic.routines ?? [])
                    .filter((routine) => routine.backend === 'posthog')
                    .map((routine) => ({ id: routine.id, label: routine.name })),
                ...(context.scouts ?? []).map((scout) => ({ id: scout.id, label: scout.name })),
            ]
        case 'mission':
            return (topic.goals ?? []).map((goal) => ({ id: goal.id, label: goal.text }))
        case 'facts':
            return currentFacts(context).map((fact) => ({ id: fact.id, label: fact.text }))
        case 'sources':
            return (topic.context_sources ?? []).map((source) => ({ id: source.id, label: source.label || source.key }))
        case 'rules':
            return (topic.rules ?? []).map((rule) => ({ id: rule.id, label: rule.text }))
    }
}
