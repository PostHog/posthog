import {
    type SignalsSpacesMemoryListParams,
    type SpaceMemoryEntryApi,
    SpaceMemoryKindEnumApi,
    type UserBasicApi,
} from 'products/signals/frontend/generated/api.schemas'

import { parseSpaceApiError, spaceUserDisplayName } from '../spaceErrors'

export const MEMORY_PAGE_SIZE = 20

const LEARNED_KEY_PREFIX = 'learned:'

export type SpaceContextErrorKind = 'restricted' | 'error'

export interface ClassifiedSpaceContextError {
    kind: SpaceContextErrorKind
    message: string
}

export function classifySpaceContextError(error: unknown): ClassifiedSpaceContextError {
    const parsed = parseSpaceApiError(error, 'Could not load the context document. Try again.')
    if (parsed.status === 403) {
        return {
            kind: 'restricted',
            message: parsed.message,
        }
    }
    return {
        kind: 'error',
        message: parsed.message,
    }
}

export function parseMemoryNextPageParams(
    next: string | null | undefined,
    fallbackOffset: number,
    previousOffset: number,
    defaultLimit: number = MEMORY_PAGE_SIZE
): SignalsSpacesMemoryListParams | null {
    if (!next) {
        return null
    }
    try {
        const parsed = new URL(next, 'http://localhost')
        const rawOffset = parsed.searchParams.get('offset')
        const rawLimit = parsed.searchParams.get('limit')
        const offset = rawOffset !== null ? Number(rawOffset) : fallbackOffset
        const limit = rawLimit !== null ? Number(rawLimit) : defaultLimit
        if (!Number.isFinite(offset) || offset <= previousOffset) {
            return null
        }
        return {
            offset,
            limit: Number.isFinite(limit) && limit > 0 ? limit : defaultLimit,
        }
    } catch {
        return null
    }
}

export function mergeMemoryEntries(
    existing: readonly SpaceMemoryEntryApi[],
    incoming: readonly SpaceMemoryEntryApi[]
): SpaceMemoryEntryApi[] {
    const mergedByKey = new Map<string, SpaceMemoryEntryApi>()
    for (const entry of existing) {
        mergedByKey.set(entry.key, entry)
    }
    for (const entry of incoming) {
        mergedByKey.set(entry.key, entry)
    }
    return Array.from(mergedByKey.values())
}

export function formatContextEditor(updatedBy: UserBasicApi | null | undefined): string {
    if (!updatedBy) {
        return 'Unknown editor'
    }
    const name = spaceUserDisplayName(updatedBy)
    return name === 'Unknown' ? 'Unknown editor' : name
}

export function formatMemoryKey(key: string, kind: SpaceMemoryKindEnumApi): string {
    if (kind === SpaceMemoryKindEnumApi.Learned && key.startsWith(LEARNED_KEY_PREFIX)) {
        const stripped = key.slice(LEARNED_KEY_PREFIX.length).trim()
        return stripped || key
    }
    return key
}

export function formatScoutName(scoutName: string | null | undefined): string {
    const trimmed = scoutName?.trim()
    return trimmed || 'Unknown scout'
}
