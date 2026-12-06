import {
    type PaginatedSpaceSpecListApi,
    type SignalReportStatusEnumApi,
    SignalSpaceSpecStateEnumApi,
    type SpaceSpecApi,
    type SpaceSpecDetailApi,
} from 'products/signals/frontend/generated/api.schemas'

import type { SpaceId } from '../spaceTypes'

export const SPEC_TITLE_MAX_LENGTH = 200
export const SPEC_BODY_MAX_BYTES = 100_000

export type SpaceSpecViewFilter = 'all' | 'needs_you'
export type SpecErrorField = 'title' | 'body_markdown' | 'state'
export const SPEC_ERROR_FIELDS: readonly SpecErrorField[] = ['title', 'body_markdown', 'state']
export type SpecBadgeVariant = 'default' | 'info' | 'destructive' | 'warning' | 'success' | 'completed'

export const SPEC_ACTIVE_STATE_ORDER: readonly SignalSpaceSpecStateEnumApi[] = [
    SignalSpaceSpecStateEnumApi.Proposed,
    SignalSpaceSpecStateEnumApi.Draft,
    SignalSpaceSpecStateEnumApi.Ready,
    SignalSpaceSpecStateEnumApi.Building,
    SignalSpaceSpecStateEnumApi.Done,
]

export const SPEC_STATE_LABELS: Record<SignalSpaceSpecStateEnumApi, string> = {
    [SignalSpaceSpecStateEnumApi.Proposed]: 'Proposed',
    [SignalSpaceSpecStateEnumApi.Draft]: 'Draft',
    [SignalSpaceSpecStateEnumApi.Ready]: 'Ready',
    [SignalSpaceSpecStateEnumApi.Building]: 'Building',
    [SignalSpaceSpecStateEnumApi.Done]: 'Done',
    [SignalSpaceSpecStateEnumApi.Dismissed]: 'Dismissed',
}

export const SPEC_STATE_BADGE_VARIANT: Record<SignalSpaceSpecStateEnumApi, SpecBadgeVariant> = {
    [SignalSpaceSpecStateEnumApi.Proposed]: 'warning',
    [SignalSpaceSpecStateEnumApi.Draft]: 'default',
    [SignalSpaceSpecStateEnumApi.Ready]: 'success',
    [SignalSpaceSpecStateEnumApi.Building]: 'info',
    [SignalSpaceSpecStateEnumApi.Done]: 'completed',
    [SignalSpaceSpecStateEnumApi.Dismissed]: 'default',
}

export const ALLOWED_SPEC_TRANSITIONS: Record<SignalSpaceSpecStateEnumApi, readonly SignalSpaceSpecStateEnumApi[]> = {
    [SignalSpaceSpecStateEnumApi.Proposed]: [SignalSpaceSpecStateEnumApi.Draft, SignalSpaceSpecStateEnumApi.Dismissed],
    [SignalSpaceSpecStateEnumApi.Draft]: [SignalSpaceSpecStateEnumApi.Ready, SignalSpaceSpecStateEnumApi.Dismissed],
    [SignalSpaceSpecStateEnumApi.Ready]: [
        SignalSpaceSpecStateEnumApi.Draft,
        SignalSpaceSpecStateEnumApi.Building,
        SignalSpaceSpecStateEnumApi.Done,
    ],
    [SignalSpaceSpecStateEnumApi.Building]: [SignalSpaceSpecStateEnumApi.Ready, SignalSpaceSpecStateEnumApi.Done],
    [SignalSpaceSpecStateEnumApi.Done]: [],
    [SignalSpaceSpecStateEnumApi.Dismissed]: [SignalSpaceSpecStateEnumApi.Draft],
}

export interface SpecGroup {
    state: SignalSpaceSpecStateEnumApi
    label: string
    specs: SpaceSpecApi[]
}

export function groupSpecsByState(
    specs: readonly SpaceSpecApi[],
    viewFilter: SpaceSpecViewFilter,
    showDismissed: boolean
): SpecGroup[] {
    const byState = new Map<SignalSpaceSpecStateEnumApi, SpaceSpecApi[]>()
    for (const spec of specs) {
        const list = byState.get(spec.state)
        if (list) {
            list.push(spec)
        } else {
            byState.set(spec.state, [spec])
        }
    }

    const orderedStates: readonly SignalSpaceSpecStateEnumApi[] =
        viewFilter === 'needs_you'
            ? [SignalSpaceSpecStateEnumApi.Proposed]
            : showDismissed
              ? [...SPEC_ACTIVE_STATE_ORDER, SignalSpaceSpecStateEnumApi.Dismissed]
              : SPEC_ACTIVE_STATE_ORDER

    const groups: SpecGroup[] = []
    for (const state of orderedStates) {
        const groupSpecs = byState.get(state)
        if (groupSpecs && groupSpecs.length > 0) {
            groups.push({
                state,
                label: SPEC_STATE_LABELS[state],
                specs: groupSpecs,
            })
        }
    }
    return groups
}

export function buildSpecAgentPrompt(spaceId: SpaceId, spec: Pick<SpaceSpecApi, 'id' | 'title'>): string {
    return `Read the PostHog spec "${spec.title}" with the PostHog MCP tool inbox-space-specs-get (space_id: "${spaceId}", spec_id: "${spec.id}"). Review its body and cited evidence reports, then implement what it describes.`
}

export function formatSpecEvidenceCount(count: number): string {
    return `${count} ${count === 1 ? 'report' : 'reports'}`
}

const REPORT_STATUS_LABELS: Record<SignalReportStatusEnumApi, string> = {
    potential: 'Potential',
    candidate: 'Candidate',
    in_progress: 'In progress',
    pending_input: 'Pending input',
    ready: 'Ready',
    monitoring: 'Monitoring',
    resolved: 'Resolved',
    closed: 'Closed',
    failed: 'Failed',
    deleted: 'Deleted',
    suppressed: 'Suppressed',
}

export function formatReportStatusLabel(status: SignalReportStatusEnumApi): string {
    return REPORT_STATUS_LABELS[status] ?? status
}

export interface SpecDraftValidationError {
    field: 'title' | 'body_markdown'
    message: string
}

export function utf8ByteLength(text: string): number {
    if (typeof TextEncoder !== 'undefined') {
        return new TextEncoder().encode(text).length
    }
    return encodeURIComponent(text).replace(/%[0-9A-F]{2}/g, '_').length
}

export function validateSpecDraft(rawTitle: string, bodyMarkdown: string): SpecDraftValidationError | null {
    const trimmed = rawTitle.trim()
    if (!trimmed) {
        return { field: 'title', message: 'Give the spec a title.' }
    }
    if (trimmed.length > SPEC_TITLE_MAX_LENGTH) {
        return { field: 'title', message: `Use ${SPEC_TITLE_MAX_LENGTH} characters or fewer.` }
    }
    if (utf8ByteLength(bodyMarkdown) > SPEC_BODY_MAX_BYTES) {
        return { field: 'body_markdown', message: 'Keep the body under 100,000 bytes.' }
    }
    return null
}

export function specTransitionToastTitle(nextState: SignalSpaceSpecStateEnumApi): string {
    switch (nextState) {
        case SignalSpaceSpecStateEnumApi.Draft:
            return 'Moved to draft'
        case SignalSpaceSpecStateEnumApi.Ready:
            return 'Marked ready'
        case SignalSpaceSpecStateEnumApi.Building:
            return 'Marked as building'
        case SignalSpaceSpecStateEnumApi.Done:
            return 'Marked done'
        case SignalSpaceSpecStateEnumApi.Dismissed:
            return 'Spec dismissed'
        default:
            return 'Spec updated'
    }
}

export function upsertSpecInResponse(
    state: PaginatedSpaceSpecListApi | null,
    spec: SpaceSpecApi
): PaginatedSpaceSpecListApi | null {
    if (!state) {
        return null
    }
    const exists = state.results.some((candidate) => candidate.id === spec.id)
    const results = exists
        ? state.results.map((candidate) => (candidate.id === spec.id ? spec : candidate))
        : [spec, ...state.results]
    return { ...state, count: exists ? state.count : state.count + 1, results }
}

export function applyInFlightSpecMutations(
    mergedById: Map<string, SpaceSpecApi>,
    serverCount: number,
    mutatedSpecs: Map<string, { seq: number; spec: SpaceSpecApi }> | undefined,
    requestSeq: number
): number {
    if (!mutatedSpecs) {
        return serverCount
    }
    let nextCount = serverCount
    for (const [specId, entry] of mutatedSpecs.entries()) {
        if (entry.seq > requestSeq) {
            if (!mergedById.has(specId)) {
                nextCount += 1
            }
            mergedById.set(specId, entry.spec)
        }
    }
    return nextCount
}

export function findSpecById(
    specs: readonly SpaceSpecApi[],
    localSpecsById: Record<string, SpaceSpecApi>,
    currentSpecDetail: SpaceSpecDetailApi | null,
    specId: string
): SpaceSpecApi | null {
    const listed = specs.find((candidate) => candidate.id === specId)
    if (listed) {
        return listed
    }
    if (Object.prototype.hasOwnProperty.call(localSpecsById, specId)) {
        return localSpecsById[specId]
    }
    return currentSpecDetail?.id === specId ? currentSpecDetail : null
}

export function isSpecUpdating(updatingSpecIds: Record<string, boolean>, specId: string | undefined): boolean {
    return Boolean(specId && Object.prototype.hasOwnProperty.call(updatingSpecIds, specId) && updatingSpecIds[specId])
}
