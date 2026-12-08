import { stripMarkdown } from 'lib/utils/markdown'
import { urls } from 'scenes/urls'

import type { HogFactApi, HogSnapshotApi, HogTopicStateApi } from './generated/api.schemas'
import { changedPermissions } from './hogPermissionValues'
import { needTitle, reportThreads, reviewThreads, unopenedScoutReports, visibleTask } from './hogWorkState'

export const sections = {
    needs: 'Needs you',
    tasks: 'Tasks',
    inbox: 'Inbox',
    files: 'Files',
    routines: 'Routines',
    mission: 'Mission and goals',
    facts: 'Facts',
    sources: 'Sources',
    rules: 'Permissions',
} as const

export type HogSection = keyof typeof sections | 'chat'

export const sectionKeys = Object.keys(sections) as (keyof typeof sections)[]

export const HOG_NAME_MAX_LENGTH = 80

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

export function hogPreview(snapshot: HogSnapshotApi): { text: string; at?: string } {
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
        if (state.archived_threads.includes(thread.id)) {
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
    for (const task of state.tasks) {
        consider(task.updated_at, task.result ?? undefined)
    }
    return { text: stripMarkdown(text), at: at || undefined }
}

export function currentFacts(context: HogTopicStateApi): HogFactApi[] {
    return context.topic.facts.filter((fact) => !fact.withdrawn_at && !fact.superseded_by && !fact.invalidated_by)
}

interface SectionItem {
    id: string
    label: string
}

export function sectionItems(context: HogTopicStateApi, section: keyof typeof sections): SectionItem[] {
    const { topic } = context
    const { tasks } = context
    switch (section) {
        case 'needs':
            return reviewThreads(context).map((thread) => ({
                id: thread.id,
                label: thread.need ? needTitle(context, thread.need, thread.subject) : thread.subject,
            }))
        case 'tasks':
            return tasks.filter(visibleTask).map((task) => ({ id: task.id, label: task.title }))
        case 'inbox':
            return [
                ...reportThreads(context).map((thread) => ({ id: thread.id, label: thread.subject || thread.summary })),
                ...unopenedScoutReports(context).map((report) => ({ id: report.id, label: report.title })),
            ]
        case 'files':
            return []
        case 'routines':
            return [
                ...topic.routines
                    .filter((routine) => routine.backend === 'posthog')
                    .map((routine) => ({ id: routine.id, label: routine.name })),
                ...(context.scouts ?? []).map((scout) => ({ id: scout.id, label: scout.name })),
            ]
        case 'mission':
            return topic.goals.map((goal) => ({ id: goal.id, label: goal.text }))
        case 'facts':
            return currentFacts(context).map((fact) => ({ id: fact.id, label: fact.text }))
        case 'sources':
            return topic.context_sources.map((source) => ({ id: source.id, label: source.label || source.key }))
        case 'rules':
            return changedPermissions(context).map((row) => ({ id: row.key, label: `${row.label}: ${row.value}` }))
    }
}
