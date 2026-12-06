import { FIRST_REPORT_SCOUT_NAME, FIRST_SPACE_SCOUT_NAME } from 'lib/constants'

import type { SignalScoutConfigApi, SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import { mockScoutConfigs } from '../../inbox/__mocks__/scoutConfigs'
import {
    hasUnknownScoutSpace,
    indexSpacesById,
    isScoutVisibleToUser,
    partitionAddableScouts,
    resolveScoutSpace,
    scoutEmptyRunHistoryLabel,
    scoutRowStatus,
    type ScoutRunHistoryState,
} from './spaceScoutsUtils'

const SPACE_A_ID = '11111111-1111-4111-8111-111111111111'
const SPACE_B_ID = '22222222-2222-4222-8222-222222222222'
const DELETED_SPACE_ID = '99999999-9999-4999-8999-999999999999'

function makeSpace(id: string, name: string): SpaceApi {
    return {
        id,
        name,
        description: `${name} space.`,
        collection_id: id,
        collection_path: name,
        context_notebook_short_id: `nb-${name.toLowerCase()}`,
        goals: [],
        counts: { open_reports: 0, scouts: 0, open_specs: 0 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-01T10:00:00Z',
    }
}

function makeScout(overrides: Partial<SignalScoutConfigApi>): SignalScoutConfigApi {
    return {
        ...mockScoutConfigs[0],
        ...overrides,
    }
}

describe('spaceScoutsUtils', () => {
    const spacesById = indexSpacesById([makeSpace(SPACE_A_ID, 'Checkout'), makeSpace(SPACE_B_ID, 'Mobile app')])

    it('resolves live space ids and treats missing or deleted ids as null', () => {
        expect(resolveScoutSpace(SPACE_A_ID, spacesById)?.name).toBe('Checkout')
        expect(resolveScoutSpace(null, spacesById)).toBeNull()
        expect(resolveScoutSpace(undefined, spacesById)).toBeNull()
        expect(resolveScoutSpace(DELETED_SPACE_ID, spacesById)).toBeNull()
    })

    it('partitions addable scouts into unassigned (including deleted spaces) and other live spaces', () => {
        const inCurrent = makeScout({ id: 'scout-1', display_name: 'Already here', space_id: SPACE_A_ID })
        const projectWide = makeScout({ id: 'scout-2', display_name: 'Zeta Errors', space_id: null })
        const orphaned = makeScout({ id: 'scout-3', display_name: 'Alpha Orphan', space_id: DELETED_SPACE_ID })
        const inOther = makeScout({ id: 'scout-4', display_name: 'Crash Watch', space_id: SPACE_B_ID })

        const result = partitionAddableScouts([inCurrent, projectWide, orphaned, inOther], SPACE_A_ID, spacesById)

        expect(result.unassigned.map((scout) => scout.id)).toEqual(['scout-3', 'scout-2'])
        expect(result.inOtherSpaces.map(({ scout, space }) => [scout.id, space.name])).toEqual([
            ['scout-4', 'Mobile app'],
        ])
    })

    it('filters addable scouts by scout name, skill name, or current space name', () => {
        const projectWide = makeScout({
            id: 'scout-1',
            display_name: 'Error Tracking',
            skill_name: 'signals-scout-error-tracking',
            space_id: null,
        })
        const inOther = makeScout({
            id: 'scout-2',
            display_name: 'Crash Watch',
            skill_name: 'signals-scout-crash-watch',
            description: 'Mobile app crash regressions.',
            space_id: SPACE_B_ID,
        })

        expect(partitionAddableScouts([projectWide, inOther], SPACE_A_ID, spacesById, 'mobile')).toEqual({
            unassigned: [],
            inOtherSpaces: [{ scout: inOther, space: spacesById.get(SPACE_B_ID) }],
        })
        expect(partitionAddableScouts([projectWide, inOther], SPACE_A_ID, spacesById, 'error')).toEqual({
            unassigned: [projectWide],
            inOtherSpaces: [],
        })
    })

    it.each<[string, Partial<SignalScoutConfigApi>, { label: string; variant: string }]>([
        ['active scout', { enabled: true, status: 'active', emit: true }, { label: 'On', variant: 'success' }],
        ['dry-run scout', { enabled: true, status: 'active', emit: false }, { label: 'Dry run', variant: 'info' }],
        ['user-paused scout', { enabled: false, status: 'paused_by_user' }, { label: 'Paused', variant: 'default' }],
        [
            'system-paused scout',
            { enabled: false, status: 'paused_by_system', pause_reason: 'repeated_failures' },
            { label: 'Paused by system', variant: 'destructive' },
        ],
        [
            'pending pause for ignored reports',
            { enabled: true, status: 'pending_pause', pause_reason: 'ignored' },
            { label: 'Pausing soon', variant: 'warning' },
        ],
        [
            'pending pause for quiet scout',
            { enabled: true, status: 'pending_pause', pause_reason: 'no_output' },
            { label: 'Quiet', variant: 'warning' },
        ],
        [
            'retired scout',
            { enabled: false, status: 'paused_by_system', pause_reason: 'retired' },
            { label: 'Retired', variant: 'destructive' },
        ],
    ])('derives status badge for %s', (_label, overrides, expected) => {
        const scout = makeScout(overrides)
        expect(scoutRowStatus(scout, undefined, new Date('2026-12-05T12:00:00Z'))).toEqual(expected)
    })

    it.each<[string, boolean, boolean]>([
        [FIRST_REPORT_SCOUT_NAME, false, false],
        [FIRST_REPORT_SCOUT_NAME, true, true],
        [FIRST_SPACE_SCOUT_NAME, false, false],
        [FIRST_SPACE_SCOUT_NAME, true, true],
        ['signals-scout-error-tracking', false, true],
    ])('visibility for %s with staff=%s is %s', (skillName, isStaff, expected) => {
        expect(isScoutVisibleToUser({ skill_name: skillName }, isStaff)).toBe(expected)
    })

    it.each<[ScoutRunHistoryState, string]>([
        ['loading', '…'],
        ['unavailable', 'History unavailable'],
        ['unknown', ''],
        ['loaded', 'No recent runs'],
    ])('formats empty run history for %s as %s', (state, expected) => {
        expect(scoutEmptyRunHistoryLabel(state)).toBe(expected)
    })

    it('detects scouts whose space_id is missing from the live spaces lookup', () => {
        const known = makeScout({ id: 'scout-known', space_id: SPACE_B_ID })
        const current = makeScout({ id: 'scout-current', space_id: SPACE_A_ID })
        const unassigned = makeScout({ id: 'scout-free', space_id: null })
        const unknown = makeScout({ id: 'scout-unknown', space_id: DELETED_SPACE_ID })

        expect(hasUnknownScoutSpace([known, current, unassigned], SPACE_A_ID, spacesById)).toBe(false)
        expect(hasUnknownScoutSpace([known, unknown], SPACE_A_ID, spacesById)).toBe(true)
    })
})
