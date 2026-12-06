import { isSystemScoutName } from 'lib/constants'
import { shortTimeZone } from 'lib/utils/timezones'

import type { SignalScoutConfigApi, SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import {
    compareScoutsByName,
    scoutCadenceLabel,
    scoutCadenceNamesClockTime,
    scoutGroup,
} from '../../inbox/utils/scoutGroups'
import {
    deriveRunOutcome,
    runStripEmptyLabel,
    scoutDisplayName,
    type ScoutRollup,
    type ScoutRunOutcome,
    scoutRunOutcomeLabel,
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

export interface SpaceScoutRowViewModel {
    name: string
    status: ScoutRowStatus
    cadence: string
    timezoneLabel: string | null
    hasLatestRun: boolean
    lastRunAt: string | null
    lastRunOutcome: ScoutRunOutcome | null
    lastRunOutcomeText: string | null
    emptyRunHistoryLabel: string | null
}

function latestRunSummary(
    latestRun: NonNullable<ScoutRollup['latestRun']> | null,
    runHistoryState: ScoutRunHistoryState,
    now: Date
): Pick<
    SpaceScoutRowViewModel,
    'hasLatestRun' | 'lastRunAt' | 'lastRunOutcome' | 'lastRunOutcomeText' | 'emptyRunHistoryLabel'
> {
    if (!latestRun) {
        return {
            hasLatestRun: false,
            lastRunAt: null,
            lastRunOutcome: null,
            lastRunOutcomeText: null,
            emptyRunHistoryLabel: scoutEmptyRunHistoryLabel(runHistoryState),
        }
    }
    return {
        hasLatestRun: true,
        lastRunAt: latestRun.started_at ?? latestRun.completed_at ?? latestRun.created_at,
        lastRunOutcome: deriveRunOutcome(latestRun, now),
        lastRunOutcomeText: scoutRunOutcomeLabel(latestRun, now),
        emptyRunHistoryLabel: null,
    }
}

export function deriveSpaceScoutRowViewModel(
    scout: SignalScoutConfigApi,
    rollup: ScoutRollup | undefined,
    runHistoryState: ScoutRunHistoryState,
    timezone: string | undefined,
    now: Date
): SpaceScoutRowViewModel {
    const timezoneLabel = scoutCadenceNamesClockTime(scout) && timezone ? (shortTimeZone(timezone) ?? timezone) : null
    return {
        name: scoutDisplayName(scout),
        status: scoutRowStatus(scout, rollup, now),
        cadence: scoutCadenceLabel(scout),
        timezoneLabel,
        ...latestRunSummary(rollup?.latestRun ?? null, runHistoryState, now),
    }
}

export type SpaceScoutsTabState = 'loading' | 'error' | 'empty' | 'list'

export function resolveSpaceScoutsTabState(params: {
    scouts: readonly SignalScoutConfigApi[] | null
    sortedScoutsCount: number
    scoutsLoading: boolean
    scoutsResolving: boolean
    scoutsStale: boolean
    scoutsUnavailable: boolean
}): SpaceScoutsTabState {
    const waitingForInitialOrStaleRefresh =
        params.scoutsLoading && (params.scouts === null || (params.scoutsStale && params.sortedScoutsCount === 0))
    if (params.scoutsResolving || waitingForInitialOrStaleRefresh) {
        return 'loading'
    }
    if (params.scoutsUnavailable) {
        return 'error'
    }
    return params.sortedScoutsCount === 0 ? 'empty' : 'list'
}

function areAddDialogSpacesPending(params: {
    currentTeamId: number | null
    spacesLoaded: boolean
    spacesLoading: boolean
    spacesResponseLoading: boolean
    spacesUnavailable: boolean
}): boolean {
    if (params.spacesResponseLoading) {
        return true
    }
    return !params.spacesLoaded && !params.spacesUnavailable && (params.currentTeamId === null || params.spacesLoading)
}

export function computeAddDialogLoading(params: {
    addDialogOpen: boolean
    spacesEnabled: boolean
    currentTeamId: number | null
    allProjectScouts: readonly SignalScoutConfigApi[] | null
    allProjectScoutsLoading: boolean
    allProjectScoutsUnavailable: boolean
    spacesLoaded: boolean
    spacesLoading: boolean
    spacesResponseLoading: boolean
    spacesUnavailable: boolean
    unknownSpaceRefreshNeeded: boolean
}): boolean {
    if (!params.addDialogOpen || !params.spacesEnabled) {
        return false
    }
    const scoutsPending =
        params.allProjectScoutsLoading || (params.allProjectScouts === null && !params.allProjectScoutsUnavailable)
    return scoutsPending || areAddDialogSpacesPending(params) || params.unknownSpaceRefreshNeeded
}

export function summarizeSelectedScoutsForAdd(
    visibleProjectScouts: readonly SignalScoutConfigApi[],
    scoutIds: readonly string[],
    currentSpaceId: SpaceId,
    spacesById: ReadonlyMap<string, SpaceApi>
): { singleScoutName: string | null; movedCount: number; movedFromSpaceIds: Set<SpaceId> } {
    const selectedScouts = visibleProjectScouts.filter((scout) => scoutIds.includes(scout.id))
    const singleScoutName =
        scoutIds.length === 1 && selectedScouts.length === 1 ? scoutDisplayName(selectedScouts[0]) : null
    const movedScouts = selectedScouts.filter(
        (scout) => resolveScoutSpace(scout.space_id, spacesById) !== null && scout.space_id !== currentSpaceId
    )
    const movedFromSpaceIds = new Set<SpaceId>(
        movedScouts.map((scout) => scout.space_id).filter((id): id is SpaceId => Boolean(id))
    )
    return { singleScoutName, movedCount: movedScouts.length, movedFromSpaceIds }
}
