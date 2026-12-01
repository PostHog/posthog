import { objectsEqual } from 'lib/utils/objects'
import { hashCodeForString } from 'lib/utils/strings'

// pinned: URL search param the composer handoff adds to the draft URL, so the wizard knows where the draft came from
export const COMPOSER_DRAFT_PARAM = 'from'
export const COMPOSER_DRAFT_VALUE = 'ai_composer'

const COMPOSER_DRAFTS_STORAGE_KEY = 'broadcasts-ai-composer-drafts'
// pinned: session storage key
const ENTRY_SOURCES_STORAGE_KEY = 'broadcasts-entry-sources'

export type BroadcastPath = 'composer' | 'manual'

export type BroadcastField = 'name' | 'audience' | 'goal' | 'sender' | 'subject' | 'body'

export type BroadcastFieldSnapshot = Record<BroadcastField, unknown>

export interface ComposerDraftState {
    agentDraft: BroadcastFieldSnapshot
    agentEdits: number
}

const BROADCAST_FIELDS: BroadcastField[] = ['name', 'audience', 'goal', 'sender', 'subject', 'body']

function readComposerDrafts(): Record<string, ComposerDraftState> {
    try {
        const stored = JSON.parse(sessionStorage.getItem(COMPOSER_DRAFTS_STORAGE_KEY) || '{}')
        return stored && typeof stored === 'object' && !Array.isArray(stored) ? stored : {}
    } catch {
        return {}
    }
}

export function saveComposerDraft(broadcastId: string, state: ComposerDraftState): void {
    try {
        sessionStorage.setItem(
            COMPOSER_DRAFTS_STORAGE_KEY,
            JSON.stringify({ ...readComposerDrafts(), [broadcastId]: state })
        )
    } catch {}
}

export function loadComposerDraft(broadcastId: string | null | undefined): ComposerDraftState | null {
    return broadcastId ? (readComposerDrafts()[broadcastId] ?? null) : null
}

export function broadcastPath(broadcastId: string | null | undefined): BroadcastPath {
    return loadComposerDraft(broadcastId) ? 'composer' : 'manual'
}

export function snapshotBroadcast(flow: {
    name?: string | null
    conversion?: { events?: unknown[] | null; filters?: unknown[] | null; window?: unknown } | null
    actions?: unknown
}): BroadcastFieldSnapshot {
    const actions = (Array.isArray(flow.actions) ? flow.actions : []) as Record<string, any>[]
    const trigger = actions.find((action) => action.type === 'trigger')
    const email = actions.find((action) => action.type === 'function_email')?.config?.inputs?.email?.value
    const conversion = flow.conversion
    const hasGoal = !!conversion && ((conversion.events?.length ?? 0) > 0 || (conversion.filters?.length ?? 0) > 0)
    return {
        name: flow.name ?? '',
        audience: trigger?.config?.filters?.properties ?? [],
        goal: hasGoal
            ? { events: conversion.events ?? [], filters: conversion.filters ?? [], window: conversion.window }
            : null,
        sender: email?.from?.integrationId ?? null,
        subject: email?.subject ?? '',
        body: hashCodeForString(email?.html ?? ''),
    }
}

export function advanceAgentDraft(
    agentDraft: BroadcastFieldSnapshot,
    latest: BroadcastFieldSnapshot,
    base: BroadcastFieldSnapshot | null
): BroadcastFieldSnapshot {
    const next = { ...agentDraft }
    for (const field of BROADCAST_FIELDS) {
        if (!base || !objectsEqual(latest[field], base[field])) {
            next[field] = latest[field]
        }
    }
    return next
}

export function editedFields(agentDraft: BroadcastFieldSnapshot, current: BroadcastFieldSnapshot): BroadcastField[] {
    return BROADCAST_FIELDS.filter((field) => !objectsEqual(agentDraft[field], current[field]))
}

function readEntrySources(): Record<string, string> {
    try {
        const stored = JSON.parse(sessionStorage.getItem(ENTRY_SOURCES_STORAGE_KEY) || '{}')
        return stored && typeof stored === 'object' && !Array.isArray(stored) ? stored : {}
    } catch {
        return {}
    }
}

export function saveEntrySource(broadcastId: string, source: string): void {
    try {
        sessionStorage.setItem(
            ENTRY_SOURCES_STORAGE_KEY,
            JSON.stringify({ ...readEntrySources(), [broadcastId]: source })
        )
    } catch {}
}

export function loadEntrySource(broadcastId: string | null | undefined): string | null {
    return broadcastId ? (readEntrySources()[broadcastId] ?? null) : null
}
