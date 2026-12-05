import { isSystemScoutName } from 'lib/constants'

import type { SignalScoutConfigApi, SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import { compareScoutsByName, scoutGroup } from '../../inbox/utils/scoutGroups'
import {
    runStripEmptyLabel,
    scoutDisplayName,
    type ScoutRollup,
    type ScoutRunOutcome,
} from '../../inbox/utils/scoutRunsWindow'
import type { SpaceId } from '../spaceTypes'

export type ScoutRunHistoryState = 'loading' | 'unavailable' | 'unknown' | 'loaded'

export function isScoutVisibleToUser(scout: Pick<SignalScoutConfigApi, 'skill_name'>, isStaff: boolean): boolean {
    return isStaff || !isSystemScoutName(scout.skill_name)
}

export function scoutEmptyRunHistoryLabel(state: ScoutRunHistoryState): string {
    if (state === 'loading') {
        return runStripEmptyLabel({ loadedOnce: false, coversFleet: true })
    }
    if (state === 'unavailable') {
        return runStripEmptyLabel({ loadedOnce: true, coversFleet: false })
    }
    if (state === 'unknown') {
        return ''
    }
    return 'No recent runs'
}

export function hasUnknownScoutSpace(
    scouts: readonly SignalScoutConfigApi[],
    currentSpaceId: SpaceId,
    spacesById: ReadonlyMap<string, SpaceApi>
): boolean {
    return scouts.some(
        (scout) =>
            typeof scout.space_id === 'string' &&
            scout.space_id !== '' &&
            scout.space_id !== currentSpaceId &&
            !spacesById.has(scout.space_id)
    )
}

export interface ScoutInOtherSpace {
    scout: SignalScoutConfigApi
    space: SpaceApi
}

export interface AddableScoutsPartition {
    unassigned: SignalScoutConfigApi[]
    inOtherSpaces: ScoutInOtherSpace[]
}

export type ScoutRowStatusVariant = 'default' | 'info' | 'warning' | 'success' | 'destructive'

export interface ScoutRowStatus {
    label: string
    variant: ScoutRowStatusVariant
}

export function indexSpacesById(spaces: readonly SpaceApi[]): Map<string, SpaceApi> {
    const byId = new Map<string, SpaceApi>()
    for (const space of spaces) {
        byId.set(space.id, space)
    }
    return byId
}

// A scout's space_id can still point to a deleted collection; treat any id outside the live list as no space.
export function resolveScoutSpace(
    spaceId: string | null | undefined,
    spacesById: ReadonlyMap<string, SpaceApi>
): SpaceApi | null {
    if (!spaceId) {
        return null
    }
    return spacesById.get(spaceId) ?? null
}

function scoutMatchesSearch(scout: SignalScoutConfigApi, needle: string, spaceName?: string): boolean {
    if (!needle) {
        return true
    }
    const candidates = [scoutDisplayName(scout), scout.skill_name, scout.description, spaceName ?? '']
    return candidates.some((value) => value.toLowerCase().includes(needle))
}

// The backend refuses a built-in scout in a space, so the add dialog never offers one, not even to staff,
// who see built-in scouts elsewhere.
export function isScoutAddableToSpace(
    scout: Pick<SignalScoutConfigApi, 'skill_name' | 'space_id'>,
    spaceId: SpaceId
): boolean {
    return scout.space_id !== spaceId && !isSystemScoutName(scout.skill_name)
}

export function partitionAddableScouts(
    allScouts: readonly SignalScoutConfigApi[],
    currentSpaceId: SpaceId,
    spacesById: ReadonlyMap<string, SpaceApi>,
    search = ''
): AddableScoutsPartition {
    const needle = search.trim().toLowerCase()
    const unassigned: SignalScoutConfigApi[] = []
    const inOtherSpaces: ScoutInOtherSpace[] = []

    const sorted = [...allScouts].sort(compareScoutsByName)
    for (const scout of sorted) {
        if (!isScoutAddableToSpace(scout, currentSpaceId)) {
            continue
        }
        const otherSpace = resolveScoutSpace(scout.space_id, spacesById)
        if (otherSpace) {
            if (scoutMatchesSearch(scout, needle, otherSpace.name)) {
                inOtherSpaces.push({ scout, space: otherSpace })
            }
        } else if (scoutMatchesSearch(scout, needle)) {
            unassigned.push(scout)
        }
    }

    return { unassigned, inOtherSpaces }
}

export function scoutRowStatus(
    config: SignalScoutConfigApi,
    rollup: ScoutRollup | undefined,
    now: Date
): ScoutRowStatus {
    if (config.pause_reason === 'retired') {
        return { label: 'Retired', variant: 'destructive' }
    }
    const group = scoutGroup(config, rollup, now)
    if (group === 'needs_you') {
        if (config.status === 'paused_by_system') {
            return { label: 'Paused by system', variant: 'destructive' }
        }
        return {
            label: config.pause_reason === 'ignored' ? 'Pausing soon' : 'Quiet',
            variant: 'warning',
        }
    }
    if (group === 'off') {
        return { label: 'Paused', variant: 'default' }
    }
    if (group === 'dry_run') {
        return { label: 'Dry run', variant: 'info' }
    }
    return { label: 'On', variant: 'success' }
}

export function scoutRunOutcomeToneClass(outcome: ScoutRunOutcome): string {
    switch (outcome) {
        case 'error':
        case 'timed_out':
        case 'stuck':
            return 'text-destructive-foreground'
        case 'emitted':
        case 'reported':
            return 'text-success-foreground'
        case 'running':
        case 'queued':
            return 'text-info-foreground'
        case 'quiet':
        case 'unknown':
            return 'text-muted-foreground'
    }
}
