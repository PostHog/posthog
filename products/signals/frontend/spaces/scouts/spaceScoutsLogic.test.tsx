import { MOCK_DEFAULT_TEAM, MOCK_DEFAULT_USER } from '~/lib/api.mock'

import '@testing-library/jest-dom'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { toast, TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS, FIRST_REPORT_SCOUT_NAME } from 'lib/constants'
import { dayjs } from 'lib/dayjs'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    type PaginatedSpaceListApi,
    type SignalScoutConfigApi,
    type SignalScoutRunSummaryApi,
    type SpaceApi,
    type SpaceScoutsAddApi,
    SpaceSetupStatusEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { mockScoutConfigs } from '../../inbox/__mocks__/scoutConfigs'
import { scoutFleetLogic } from '../../inbox/logics/scoutFleetLogic'
import { spaceLogic } from '../spaceLogic'
import { spacesListLogic } from '../spacesListLogic'
import { SPACE_SCOUTS_EVENTS } from './spaceScoutsAnalytics'
import { spaceScoutsLogic } from './spaceScoutsLogic'
import { SpaceScoutsTab } from './SpaceScoutsTab'

function createDeferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
    let resolve!: (value: T) => void
    const promise = new Promise<T>((res) => {
        resolve = res
    })
    return { promise, resolve }
}

const SPACE_A_ID = '11111111-1111-4111-8111-111111111111'
const SPACE_B_ID = '22222222-2222-4222-8222-222222222222'
const SPACE_C_ID = '33333333-3333-4333-8333-333333333333'
const DELETED_SPACE_ID = '99999999-9999-4999-8999-999999999999'

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

function makeSpace(id: string, name: string, scoutCount = 1): SpaceApi {
    return {
        id,
        name,
        description: `${name} space.`,
        collection_id: id,
        collection_path: name,
        context_notebook_short_id: `nb-${name.toLowerCase()}`,
        goals: [],
        counts: { open_reports: 2, scouts: scoutCount, open_specs: 0 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
    }
}

function makeScout(overrides: Partial<SignalScoutConfigApi>): SignalScoutConfigApi {
    return {
        ...mockScoutConfigs[0],
        ...overrides,
    }
}

function makeRun(overrides: Partial<SignalScoutRunSummaryApi> = {}): SignalScoutRunSummaryApi {
    return {
        run_id: 'run-1',
        task_id: 'task-1',
        skill_name: mockScoutConfigs[0].skill_name,
        skill_version: 1,
        total_spend: null,
        status: 'completed',
        created_at: '2026-12-05T10:00:00Z',
        started_at: '2026-12-05T10:00:00Z',
        completed_at: '2026-12-05T10:02:00Z',
        emitted_count: 2,
        emitted_finding_ids: ['finding-1', 'finding-2'],
        emitted_report_ids: [],
        edited_report_ids: [],
        sent_message_count: 0,
        summary: 'Found two checkout errors.',
        summary_lead: 'Found two checkout errors.',
        error: null,
        failure_reason: null,
        metadata: {},
        ...overrides,
    }
}

describe('spaceScoutsLogic', () => {
    let logic: ReturnType<typeof spaceScoutsLogic.build> | null = null
    let sourceScoutsLogic: ReturnType<typeof spaceScoutsLogic.build> | null = null
    let mountedSpaceLogic: ReturnType<typeof spaceLogic.build> | null = null
    let mountedSourceSpaceLogic: ReturnType<typeof spaceLogic.build> | null = null
    let mountedListLogic: ReturnType<typeof spacesListLogic.build> | null = null
    let mountedFleetLogic: ReturnType<typeof scoutFleetLogic.build> | null = null
    let toastSuccessSpy: jest.SpyInstance
    let toastErrorSpy: jest.SpyInstance
    let captureSpy: jest.SpyInstance

    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
        toastSuccessSpy = jest.spyOn(toast, 'success').mockReturnValue('toast-id')
        toastErrorSpy = jest.spyOn(toast, 'error').mockReturnValue('toast-id')
        captureSpy = jest.spyOn(posthog, 'capture')
    })

    afterEach(() => {
        cleanup()
        logic?.unmount()
        sourceScoutsLogic?.unmount()
        mountedSpaceLogic?.unmount()
        mountedSourceSpaceLogic?.unmount()
        mountedListLogic?.unmount()
        mountedFleetLogic?.unmount()
        logic = null
        sourceScoutsLogic = null
        mountedSpaceLogic = null
        mountedSourceSpaceLogic = null
        mountedListLogic = null
        mountedFleetLogic = null
        jest.restoreAllMocks()
    })

    it.each([
        [
            'self-driving-spaces is off',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
            },
        ],
        [
            'self-driving-quill-ui is control',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'control',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
            },
        ],
        ['feature flags have not arrived yet', null],
    ])('sends no requests and renders nothing when %s', async (_label, flags) => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => {
                    requests += 1
                    return [200, []]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => {
                    requests += 1
                    return [200, []]
                },
                '/api/projects/:team_id/signals/spaces/': () => {
                    requests += 1
                    return [200, { count: 0, next: null, previous: null, results: [] }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => {
                    requests += 1
                    return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                },
            },
        })
        if (flags !== null) {
            featureFlagLogic.actions.setFeatureFlags([], flags)
        }

        const { container } = render(<SpaceScoutsTab spaceId={SPACE_A_ID} />)
        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toBe(0)
        expect(container).toBeEmptyDOMElement()
        expect(logic.values.scouts).toBeNull()
    })

    it('stays in loading state when team id is not known yet, then loads scouts with space_id once the team arrives', async () => {
        const seenSpaceIds: Array<string | null> = []
        const scoutInSpace = makeScout({ id: 'scout-a', display_name: 'Checkout Watch', space_id: SPACE_A_ID })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                    seenSpaceIds.push(new URL(request.url).searchParams.get('space_id'))
                    return [200, [scoutInSpace]]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [
                    200,
                    [makeRun({ skill_name: scoutInSpace.skill_name })],
                ],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout')] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })

        teamLogic.actions.loadCurrentTeamSuccess(null)
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(seenSpaceIds).toEqual([])
        expect(logic.values.scoutsResolving).toBe(true)

        teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()

        expect(seenSpaceIds).toEqual([SPACE_A_ID])
        expect(logic.values.scoutsResolving).toBe(false)
        expect(logic.values.sortedScouts).toEqual([scoutInSpace])
        expect(logic.values.rollups.get(scoutInSpace.skill_name)?.latestRun?.run_id).toBe('run-1')
    })

    it('loads addable scouts, partitions deleted space ids as unassigned, adds scouts via POST, and refreshes space counts', async () => {
        const inCurrent = makeScout({ id: 'scout-1', display_name: 'Current Scout', space_id: SPACE_A_ID })
        const unassigned = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
        const orphaned = makeScout({ id: 'scout-3', display_name: 'Orphan Scout', space_id: DELETED_SPACE_ID })
        const inOther = makeScout({ id: 'scout-4', display_name: 'Mobile Scout', space_id: SPACE_B_ID })

        let currentSpaceScouts = [inCurrent]
        let spaceBScouts = [inOther]
        let receivedPostBody: SpaceScoutsAddApi | null = null
        let spaceARetrieves = 0
        let spaceBRetrieves = 0
        let spacesListGets = 0

        const spacesResponse: PaginatedSpaceListApi = {
            count: 2,
            next: null,
            previous: null,
            results: [makeSpace(SPACE_A_ID, 'Checkout', 1), makeSpace(SPACE_B_ID, 'Mobile app', 1)],
        }

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    if (spaceId === SPACE_A_ID) {
                        return [200, currentSpaceScouts]
                    }
                    if (spaceId === SPACE_B_ID) {
                        return [200, spaceBScouts]
                    }
                    return [200, [inCurrent, unassigned, orphaned, inOther]]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => {
                    spacesListGets += 1
                    return [200, spacesResponse]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => {
                    if (params.id === SPACE_B_ID) {
                        spaceBRetrieves += 1
                        return [200, makeSpace(SPACE_B_ID, 'Mobile app', spaceBScouts.length)]
                    }
                    spaceARetrieves += 1
                    return [200, makeSpace(SPACE_A_ID, 'Checkout', currentSpaceScouts.length)]
                },
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/': async ({ request }) => {
                    receivedPostBody = (await request.json()) as SpaceScoutsAddApi
                    currentSpaceScouts = [
                        inCurrent,
                        { ...unassigned, space_id: SPACE_A_ID },
                        { ...inOther, space_id: SPACE_A_ID },
                    ]
                    spaceBScouts = []
                    return [200, makeSpace(SPACE_A_ID, 'Checkout', 3)]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        mountedListLogic = spacesListLogic()
        mountedListLogic.mount()
        mountedSpaceLogic = spaceLogic({ spaceId: SPACE_A_ID })
        mountedSpaceLogic.mount()
        mountedSourceSpaceLogic = spaceLogic({ spaceId: SPACE_B_ID })
        mountedSourceSpaceLogic.mount()
        sourceScoutsLogic = spaceScoutsLogic({ spaceId: SPACE_B_ID })
        sourceScoutsLogic.mount()
        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
        await expectLogic(sourceScoutsLogic).toFinishAllListeners()
        expect(sourceScoutsLogic.values.sortedScouts.map((scout) => scout.id)).toEqual(['scout-4'])

        logic.actions.openAddDialog()
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()

        expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual(['scout-3', 'scout-2'])
        expect(logic.values.addableScouts.inOtherSpaces.map(({ scout, space }) => [scout.id, space.name])).toEqual([
            ['scout-4', 'Mobile app'],
        ])

        const spaceARetrievesBeforeSubmit = spaceARetrieves
        const spaceBRetrievesBeforeSubmit = spaceBRetrieves
        const listGetsBeforeSubmit = spacesListGets

        logic.actions.toggleScoutSelection('scout-2')
        logic.actions.toggleScoutSelection('scout-4')
        logic.actions.submitAddScouts()

        await expectLogic(logic).toDispatchActions(['addScoutsSucceeded', 'loadScoutsSuccess']).toFinishAllListeners()
        await expectLogic(sourceScoutsLogic).toFinishAllListeners()
        await expectLogic(mountedSourceSpaceLogic).toFinishAllListeners()

        expect(receivedPostBody).toEqual({ scout_ids: ['scout-2', 'scout-4'] })
        expect(logic.values.addDialogOpen).toBe(false)
        expect(logic.values.sortedScouts.map((scout) => scout.id)).toEqual(['scout-1', 'scout-4', 'scout-2'])
        expect(sourceScoutsLogic.values.sortedScouts).toEqual([])
        expect(spaceARetrieves).toBeGreaterThan(spaceARetrievesBeforeSubmit)
        expect(spaceBRetrieves).toBeGreaterThan(spaceBRetrievesBeforeSubmit)
        expect(mountedSourceSpaceLogic.values.space?.counts.scouts).toBe(0)
        expect(spacesListGets).toBeGreaterThan(listGetsBeforeSubmit)
        expect(toastSuccessSpy).toHaveBeenCalledWith({ title: 'Added 2 scouts to this space' })
    })

    it('detaches a scout via DELETE, removes it from the list, and refreshes space counts', async () => {
        const scoutA = makeScout({ id: 'scout-1', display_name: 'Checkout Watch', space_id: SPACE_A_ID })
        let currentSpaceScouts = [scoutA]
        let deletedPath: string | null = null
        let spaceRetrieves = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => [200, currentSpaceScouts],
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout', 1)] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceRetrieves += 1
                    return [200, makeSpace(SPACE_A_ID, 'Checkout', currentSpaceScouts.length)]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/:scout_id/': ({ request }) => {
                    deletedPath = new URL(request.url).pathname
                    currentSpaceScouts = []
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        mountedSpaceLogic = spaceLogic({ spaceId: SPACE_A_ID })
        mountedSpaceLogic.mount()
        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
        const initialSpaceRetrieves = spaceRetrieves

        logic.actions.requestDetachScout(scoutA)
        expect(logic.values.scoutPendingDetach).toEqual(scoutA)

        logic.actions.confirmDetachScout()
        await expectLogic(logic).toDispatchActions(['detachScoutSucceeded', 'loadScoutsSuccess']).toFinishAllListeners()

        expect(deletedPath).toMatch(new RegExp(`/signals/spaces/${SPACE_A_ID}/scouts/scout-1/$`))
        expect(logic.values.scoutPendingDetach).toBeNull()
        expect(logic.values.sortedScouts).toEqual([])
        expect(spaceRetrieves).toBeGreaterThan(initialSpaceRetrieves)
        expect(toastSuccessSpy).toHaveBeenCalledWith({ title: 'Removed Checkout Watch from this space' })
    })

    it('surfaces API errors on load, add, and detach without losing dialog state', async () => {
        const scoutA = makeScout({ id: 'scout-1', display_name: 'Checkout Watch', space_id: SPACE_A_ID })
        const scoutB = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
        let failList = true

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    if (spaceId === SPACE_A_ID) {
                        return failList ? [500, { detail: 'Server unavailable' }] : [200, [scoutA]]
                    }
                    return [200, [scoutA, scoutB]]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout', 1)] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/': () => [
                    400,
                    { detail: 'No scout with the ID scout-2 in this project.' },
                ],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/:scout_id/': () => [
                    403,
                    { detail: 'You do not have permission to change this space.' },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadScoutsFailure']).toFinishAllListeners()
        expect(logic.values.scoutsUnavailable).toBe(true)

        failList = false
        logic.actions.loadScouts()
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
        expect(logic.values.scoutsUnavailable).toBe(false)

        logic.actions.openAddDialog()
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
        logic.actions.toggleScoutSelection('scout-2')
        logic.actions.submitAddScouts()
        await expectLogic(logic).toDispatchActions(['addScoutsFailed']).toFinishAllListeners()

        expect(logic.values.addDialogOpen).toBe(true)
        expect(logic.values.addingScouts).toBe(false)
        expect(logic.values.addError).toBe('No scout with the ID scout-2 in this project.')

        logic.actions.closeAddDialog()
        logic.actions.requestDetachScout(scoutA)
        logic.actions.confirmDetachScout()
        await expectLogic(logic).toDispatchActions(['detachScoutFailed']).toFinishAllListeners()

        expect(logic.values.scoutPendingDetach).toEqual(scoutA)
        expect(logic.values.detachingScout).toBe(false)
        expect(logic.values.detachError).toBe('You do not have permission to change this space.')
        expect(toastErrorSpy).not.toHaveBeenCalled()
    })

    it('withholds add choices and blocks submit when a spaces refresh fails after an earlier successful load', async () => {
        const inOther = makeScout({ id: 'scout-other', display_name: 'Mobile Scout', space_id: SPACE_B_ID })
        let failSpaces = false
        let postCalls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    return [200, spaceId === SPACE_A_ID ? [] : [inOther]]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () =>
                    failSpaces
                        ? [500, { detail: 'Spaces unavailable' }]
                        : [
                              200,
                              {
                                  count: 2,
                                  next: null,
                                  previous: null,
                                  results: [makeSpace(SPACE_A_ID, 'Checkout', 0), makeSpace(SPACE_B_ID, 'Mobile app')],
                              },
                          ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/': () => {
                    postCalls += 1
                    return [200, makeSpace(SPACE_A_ID, 'Checkout', 1)]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        mountedListLogic = spacesListLogic()
        mountedListLogic.mount()
        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
        await expectLogic(mountedListLogic).toFinishAllListeners()
        expect(logic.values.spacesLoaded).toBe(true)

        failSpaces = true
        logic.actions.openAddDialog()
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
        await expectLogic(mountedListLogic).toFinishAllListeners()

        expect(logic.values.spacesLoaded).toBe(true)
        expect(logic.values.addDialogLoading).toBe(false)
        expect(logic.values.addDialogSpacesUnavailable).toBe(true)
        expect(logic.values.addDialogUnavailable).toBe(true)
        expect(logic.values.addableScouts).toEqual({ unassigned: [], inOtherSpaces: [] })
        expect(logic.values.hasAddableScouts).toBe(false)

        logic.actions.toggleScoutSelection('scout-other')
        logic.actions.submitAddScouts()
        await expectLogic(logic).toDispatchActions(['addScoutsFailed']).toFinishAllListeners()
        expect(postCalls).toBe(0)

        failSpaces = false
        logic.actions.retryAddDialog()
        await expectLogic(mountedListLogic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        expect(logic.values.addDialogUnavailable).toBe(false)
        expect(logic.values.addableScouts.unassigned).toEqual([])
        expect(logic.values.addableScouts.inOtherSpaces.map(({ scout, space }) => [scout.id, space.name])).toEqual([
            ['scout-other', 'Mobile app'],
        ])
    })

    it('waits for fresh assignments when reopening Add scout, blocks submit while spaces refresh is pending, and surfaces failed refreshes', async () => {
        const projectScout = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
        const spacesRefreshDeferred = createDeferred<[number, PaginatedSpaceListApi | { detail: string }]>()
        const thirdOpenConfigsDeferred = createDeferred<[number, SignalScoutConfigApi[] | { detail: string }]>()
        let projectListCalls = 0
        let spacesListCalls = 0
        let postCalls = 0

        const singleSpaceResponse: PaginatedSpaceListApi = {
            count: 1,
            next: null,
            previous: null,
            results: [makeSpace(SPACE_A_ID, 'Checkout', 0)],
        }

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    if (spaceId === SPACE_A_ID) {
                        return [200, []]
                    }
                    projectListCalls += 1
                    if (projectListCalls <= 2) {
                        return [200, [projectScout]]
                    }
                    return thirdOpenConfigsDeferred.promise
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => {
                    spacesListCalls += 1
                    // Call 1: initial mount, Call 2: first open, Call 3: second open (held pending), Call 4: third open.
                    if (spacesListCalls === 3) {
                        return spacesRefreshDeferred.promise
                    }
                    return [200, singleSpaceResponse]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/': () => {
                    postCalls += 1
                    return [200, makeSpace(SPACE_A_ID, 'Checkout', 1)]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        mountedListLogic = spacesListLogic()
        mountedListLogic.mount()
        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
        await expectLogic(mountedListLogic).toFinishAllListeners()

        logic.actions.openAddDialog()
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
        await expectLogic(mountedListLogic).toFinishAllListeners()
        expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual(['scout-2'])

        // Reopen: config GET settles (visibleProjectScouts is non-null) while the spaces refresh stays pending.
        logic.actions.closeAddDialog()
        logic.actions.openAddDialog()
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess'])

        expect(logic.values.visibleProjectScouts).not.toBeNull()
        expect(logic.values.addDialogUnavailable).toBe(false)
        expect(logic.values.addDialogLoading).toBe(true)
        expect(logic.values.addableScouts).toEqual({ unassigned: [], inOtherSpaces: [] })

        logic.actions.toggleScoutSelection('scout-2')
        logic.actions.submitAddScouts()
        await expectLogic(logic).toDispatchActions(['addScoutsFailed'])
        expect(postCalls).toBe(0)

        spacesRefreshDeferred.resolve([200, singleSpaceResponse])
        await expectLogic(mountedListLogic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        // Reopen again and fail the config refresh: old choices must not reappear.
        logic.actions.closeAddDialog()
        await expectLogic(mountedListLogic, () => {
            logic!.actions.openAddDialog()
        }).toDispatchActions(['loadSpaces', 'loadSpacesSuccess'])

        expect(logic.values.addDialogLoading).toBe(true)
        expect(logic.values.addableScouts).toEqual({ unassigned: [], inOtherSpaces: [] })

        thirdOpenConfigsDeferred.resolve([500, { detail: 'Refresh failed' }])
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsFailure']).toFinishAllListeners()

        expect(logic.values.addDialogLoading).toBe(false)
        expect(logic.values.addDialogUnavailable).toBe(true)
        expect(logic.values.addableScouts).toEqual({ unassigned: [], inOtherSpaces: [] })
        expect(logic.values.hasAddableScouts).toBe(false)
    })

    it.each<[string, boolean]>([
        ['moves the scout under In another space once the refreshed lookup includes the new space', true],
        ['falls back to Not in a space only after a fresh lookup still omits a deleted or hidden space', false],
    ])(
        'reloads spaces before offering choices for an unknown space_id and %s',
        async (_label, spaceExistsInFreshLookup) => {
            const movedScout = makeScout({ id: 'scout-moved', display_name: 'Billing Watch', space_id: SPACE_C_ID })
            const inFlightSpacesDeferred = createDeferred<[number, PaginatedSpaceListApi]>()
            const freshSpacesDeferred = createDeferred<[number, PaginatedSpaceListApi]>()
            let spacesGets = 0

            const olderSpaces: PaginatedSpaceListApi = {
                count: 2,
                next: null,
                previous: null,
                results: [makeSpace(SPACE_A_ID, 'Checkout', 0), makeSpace(SPACE_B_ID, 'Mobile app', 0)],
            }
            const freshSpaces: PaginatedSpaceListApi = spaceExistsInFreshLookup
                ? {
                      count: 3,
                      next: null,
                      previous: null,
                      results: [
                          makeSpace(SPACE_A_ID, 'Checkout', 0),
                          makeSpace(SPACE_B_ID, 'Mobile app', 0),
                          makeSpace(SPACE_C_ID, 'Billing', 1),
                      ],
                  }
                : olderSpaces

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                        const spaceId = new URL(request.url).searchParams.get('space_id')
                        return [200, spaceId === SPACE_A_ID ? [] : [movedScout]]
                    },
                    '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                    '/api/projects/:team_id/signals/spaces/': () => {
                        spacesGets += 1
                        if (spacesGets === 1) {
                            return inFlightSpacesDeferred.promise
                        }
                        return freshSpacesDeferred.promise
                    },
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            mountedListLogic = spacesListLogic()
            mountedListLogic.mount()
            logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadScoutsSuccess'])

            // Open Add scout while the older spaces GET is still in flight.
            logic.actions.openAddDialog()
            await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess'])
            expect(logic.values.addDialogLoading).toBe(true)
            expect(logic.values.addableScouts).toEqual({ unassigned: [], inOtherSpaces: [] })

            // Even after the older spaces GET settles, the unknown space_id must trigger a fresh lookup and hide choices.
            inFlightSpacesDeferred.resolve([200, olderSpaces])
            await expectLogic(mountedListLogic).toDispatchActions(['loadSpacesSuccess', 'loadSpaces'])
            await waitFor(() => {
                expect(spacesGets).toBe(2)
            })
            expect(logic.values.addDialogLoading).toBe(true)
            expect(logic.values.addableScouts).toEqual({ unassigned: [], inOtherSpaces: [] })

            // Once the fresh lookup settles, classify the scout using the fresh result.
            freshSpacesDeferred.resolve([200, freshSpaces])
            await expectLogic(mountedListLogic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.addDialogLoading).toBe(false)
            if (spaceExistsInFreshLookup) {
                expect(logic.values.addableScouts.unassigned).toEqual([])
                expect(
                    logic.values.addableScouts.inOtherSpaces.map(({ scout, space }) => [scout.id, space.name])
                ).toEqual([['scout-moved', 'Billing']])
            } else {
                expect(logic.values.addableScouts.inOtherSpaces).toEqual([])
                expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual(['scout-moved'])
            }
        }
    )

    it('refreshes an open Add scout dialog in another space after a membership write commits and names the original space in the toast', async () => {
        const scoutInSpaceA = makeScout({ id: 'scout-1', display_name: 'Checkout Watch', space_id: SPACE_A_ID })
        const sharedScout = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
        const addDeferred = createDeferred<[number, SpaceApi]>()
        let allProjectScouts = [scoutInSpaceA, sharedScout]

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    if (spaceId) {
                        return [200, allProjectScouts.filter((scout) => scout.space_id === spaceId)]
                    }
                    return [200, allProjectScouts]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    {
                        count: 2,
                        next: null,
                        previous: null,
                        results: [
                            makeSpace(
                                SPACE_A_ID,
                                'Checkout',
                                allProjectScouts.filter((scout) => scout.space_id === SPACE_A_ID).length
                            ),
                            makeSpace(
                                SPACE_B_ID,
                                'Mobile app',
                                allProjectScouts.filter((scout) => scout.space_id === SPACE_B_ID).length
                            ),
                        ],
                    },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/': () => addDeferred.promise,
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        mountedListLogic = spacesListLogic()
        mountedListLogic.mount()
        const spaceAMount = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        spaceAMount.mount()
        await expectLogic(spaceAMount).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
        await expectLogic(mountedListLogic).toFinishAllListeners()

        spaceAMount.actions.openAddDialog()
        await expectLogic(spaceAMount).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
        spaceAMount.actions.toggleScoutSelection('scout-2')
        spaceAMount.actions.submitAddScouts()

        // Navigate from space A to space B before A's POST commits and open B's Add scout dialog.
        spaceAMount.unmount()
        render(
            <TooltipProvider>
                <SpaceScoutsTab spaceId={SPACE_B_ID} />
            </TooltipProvider>
        )
        logic = spaceScoutsLogic({ spaceId: SPACE_B_ID })
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess'])

        logic.actions.openAddDialog()
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess'])
        await waitFor(() => {
            expect(logic!.values.addDialogLoading).toBe(false)
        })

        expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual(['scout-2'])
        expect(logic.values.addableScouts.inOtherSpaces.map(({ scout }) => scout.id)).toEqual(['scout-1'])
        logic.actions.toggleScoutSelection('scout-2')
        expect(logic.values.selectedScoutIds).toEqual(['scout-2'])

        // Space A's POST commits: space B's open dialog refreshes without closing, keeps scout-2 selected, and shows the move note.
        allProjectScouts = [scoutInSpaceA, { ...sharedScout, space_id: SPACE_A_ID }]
        addDeferred.resolve([200, makeSpace(SPACE_A_ID, 'Checkout', 2)])

        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
        await expectLogic(mountedListLogic).toFinishAllListeners()

        expect(logic.values.addDialogOpen).toBe(true)
        expect(logic.values.addDialogLoading).toBe(false)
        expect(logic.values.selectedScoutIds).toEqual(['scout-2'])
        expect(logic.values.addableScouts.unassigned).toEqual([])
        expect(logic.values.addableScouts.inOtherSpaces.map(({ scout, space }) => [scout.id, space.name])).toEqual([
            ['scout-1', 'Checkout'],
            ['scout-2', 'Checkout'],
        ])

        const otherSpacesSection = document.querySelector('[data-attr="inbox-space-add-scouts-other-spaces"]')
        expect(otherSpacesSection).not.toBeNull()
        expect(
            within(otherSpacesSection as HTMLElement).getByText(
                'Adding one of these scouts moves it out of its current space.'
            )
        ).toBeInTheDocument()
        expect(within(otherSpacesSection as HTMLElement).getByText('Project Scout')).toBeInTheDocument()
        expect(within(otherSpacesSection as HTMLElement).getAllByText(/Currently in Checkout/)).toHaveLength(2)
        expect(toastSuccessSpy).toHaveBeenCalledTimes(1)
        expect(toastSuccessSpy).toHaveBeenCalledWith({ title: 'Added 1 scout to Checkout' })
    })

    it.each(['detach', 'add'] as const)(
        'reconciles a reopened Add scout dialog and preserves a new detach confirmation when an earlier mount finishes %s',
        async (mutationKind) => {
            const scoutInSpace = makeScout({ id: 'scout-1', display_name: 'Checkout Watch', space_id: SPACE_A_ID })
            const otherScoutInSpace = makeScout({ id: 'scout-4', display_name: 'Payment Watch', space_id: SPACE_A_ID })
            const scoutTwo = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
            const scoutThree = makeScout({ id: 'scout-3', display_name: 'Third Scout', space_id: null })
            const writeDeferred = createDeferred<[number, SpaceApi | null]>()
            let allProjectScouts = [scoutInSpace, otherScoutInSpace, scoutTwo, scoutThree]

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                        const spaceId = new URL(request.url).searchParams.get('space_id')
                        if (spaceId === SPACE_A_ID) {
                            return [200, allProjectScouts.filter((scout) => scout.space_id === SPACE_A_ID)]
                        }
                        return [200, allProjectScouts]
                    },
                    '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                    '/api/projects/:team_id/signals/spaces/': () => [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [
                                makeSpace(
                                    SPACE_A_ID,
                                    'Checkout',
                                    allProjectScouts.filter((scout) => scout.space_id === SPACE_A_ID).length
                                ),
                            ],
                        },
                    ],
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                },
                post: {
                    '/api/projects/:team_id/signals/spaces/:id/scouts/': () => writeDeferred.promise,
                },
                delete: {
                    '/api/projects/:team_id/signals/spaces/:id/scouts/:scout_id/': () => writeDeferred.promise,
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const firstMount = spaceScoutsLogic({ spaceId: SPACE_A_ID })
            firstMount.mount()
            await expectLogic(firstMount).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()

            if (mutationKind === 'detach') {
                firstMount.actions.requestDetachScout(scoutInSpace)
                firstMount.actions.confirmDetachScout()
            } else {
                firstMount.actions.openAddDialog()
                await expectLogic(firstMount).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
                firstMount.actions.toggleScoutSelection('scout-2')
                firstMount.actions.submitAddScouts()
            }

            // Leave the space while the write is still in flight, then return and open a new dialog on the new mount.
            firstMount.unmount()

            logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadScoutsSuccess'])
            logic.actions.openAddDialog()
            await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess'])
            await waitFor(() => {
                expect(logic!.values.addDialogLoading).toBe(false)
            })
            if (mutationKind === 'add') {
                logic.actions.toggleScoutSelection('scout-2')
                logic.actions.toggleScoutSelection('scout-3')
            } else {
                logic.actions.toggleScoutSelection('scout-3')
                logic.actions.requestDetachScout(otherScoutInSpace)
            }

            expect(logic.values.addDialogOpen).toBe(true)
            expect(logic.values.addDialogLoading).toBe(false)
            expect(logic.values.selectedScoutIds).toEqual(mutationKind === 'add' ? ['scout-2', 'scout-3'] : ['scout-3'])

            if (mutationKind === 'detach') {
                allProjectScouts = [{ ...scoutInSpace, space_id: null }, otherScoutInSpace, scoutTwo, scoutThree]
                writeDeferred.resolve([204, null])
            } else {
                allProjectScouts = [scoutInSpace, otherScoutInSpace, { ...scoutTwo, space_id: SPACE_A_ID }, scoutThree]
                writeDeferred.resolve([200, makeSpace(SPACE_A_ID, 'Checkout', 3)])
            }

            await expectLogic(logic)
                .toDispatchActions(['loadScoutsSuccess', 'loadAllProjectScoutsSuccess'])
                .toFinishAllListeners()

            // The reopened dialog stays open with reconciled choices and selection, while the scoped list and toast reflect the write.
            expect(logic.values.addDialogOpen).toBe(true)
            expect(logic.values.addDialogLoading).toBe(false)
            expect(logic.values.allProjectScouts).not.toBeNull()
            expect(logic.values.selectedScoutIds).toEqual(['scout-3'])
            if (mutationKind === 'detach') {
                expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual([
                    'scout-1',
                    'scout-2',
                    'scout-3',
                ])
                expect(logic.values.scoutPendingDetach).toEqual(otherScoutInSpace)
                expect(logic.values.sortedScouts.map((scout) => scout.id)).toEqual(['scout-4'])
                expect(toastSuccessSpy).toHaveBeenCalledWith({ title: 'Removed Checkout Watch from Checkout' })
            } else {
                expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual(['scout-3'])
                expect(logic.values.sortedScouts.map((scout) => scout.id)).toEqual(['scout-1', 'scout-4', 'scout-2'])
                expect(toastSuccessSpy).toHaveBeenCalledWith({ title: 'Added 1 scout to Checkout' })
            }
        }
    )

    it.each<[mutationKind: 'add' | 'detach', guardState: 'active' | 'gateOff' | 'teamChanged']>([
        ['add', 'active'],
        ['detach', 'active'],
        ['add', 'gateOff'],
        ['detach', 'teamChanged'],
    ])(
        'handles a late %s failure after the initiating mount is gone when %s without leaking into a new dialog',
        async (mutationKind, guardState) => {
            const scoutInSpace = makeScout({ id: 'scout-1', display_name: 'Checkout Watch', space_id: SPACE_A_ID })
            const otherScoutInSpace = makeScout({ id: 'scout-4', display_name: 'Payment Watch', space_id: SPACE_A_ID })
            const unassignedScout = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
            const writeDeferred = createDeferred<[number, { detail: string }]>()

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                        const spaceId = new URL(request.url).searchParams.get('space_id')
                        if (spaceId === SPACE_A_ID) {
                            return [200, [scoutInSpace, otherScoutInSpace]]
                        }
                        return [200, [scoutInSpace, otherScoutInSpace, unassignedScout]]
                    },
                    '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                    '/api/projects/:team_id/signals/spaces/': () => [
                        200,
                        { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout', 2)] },
                    ],
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                },
                post: {
                    '/api/projects/:team_id/signals/spaces/:id/scouts/': () => writeDeferred.promise,
                },
                delete: {
                    '/api/projects/:team_id/signals/spaces/:id/scouts/:scout_id/': () => writeDeferred.promise,
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const firstMount = spaceScoutsLogic({ spaceId: SPACE_A_ID })
            firstMount.mount()
            await expectLogic(firstMount).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()

            if (mutationKind === 'add') {
                firstMount.actions.openAddDialog()
                await expectLogic(firstMount).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
                firstMount.actions.toggleScoutSelection('scout-2')
                firstMount.actions.submitAddScouts()
            } else {
                firstMount.actions.requestDetachScout(scoutInSpace)
                firstMount.actions.confirmDetachScout()
            }

            firstMount.unmount()

            logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadScoutsSuccess'])

            if (mutationKind === 'add') {
                logic.actions.openAddDialog()
                await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess'])
                await waitFor(() => {
                    expect(logic!.values.addDialogLoading).toBe(false)
                })
            } else {
                logic.actions.requestDetachScout(otherScoutInSpace)
            }

            if (guardState === 'gateOff') {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            } else if (guardState === 'teamChanged') {
                teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: MOCK_DEFAULT_TEAM.id + 1 })
            }

            writeDeferred.resolve([500, { detail: 'Server unavailable' }])
            await expectLogic(logic).toFinishAllListeners()
            await waitFor(() => {
                if (guardState === 'active') {
                    expect(toastErrorSpy).toHaveBeenCalledTimes(1)
                }
            })

            expect(logic.values.addError).toBeNull()
            expect(logic.values.detachError).toBeNull()
            if (mutationKind === 'detach') {
                expect(logic.values.scoutPendingDetach).toEqual(otherScoutInSpace)
            }

            if (guardState === 'active') {
                expect(toastErrorSpy).toHaveBeenCalledWith({
                    title:
                        mutationKind === 'add'
                            ? 'Could not add Project Scout to Checkout'
                            : 'Could not remove Checkout Watch from Checkout',
                    description: 'Server unavailable',
                })
            } else {
                expect(toastErrorSpy).not.toHaveBeenCalled()
            }
        }
    )

    it.each(['addDialog', 'scouts', 'latestRuns'] as const)(
        'drops a late error from a superseded %s request instead of replacing fresh data',
        async (loaderKind) => {
            const scoutA = makeScout({ id: 'scout-1', display_name: 'Checkout Watch', space_id: SPACE_A_ID })
            const scoutB = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
            const firstDeferred = createDeferred<[number, unknown]>()
            let scopedCalls = 0
            let projectCalls = 0
            let runsCalls = 0

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                        const spaceId = new URL(request.url).searchParams.get('space_id')
                        if (spaceId === SPACE_A_ID) {
                            scopedCalls += 1
                            if (loaderKind === 'scouts' && scopedCalls === 1) {
                                return firstDeferred.promise
                            }
                            return [200, [scoutA]]
                        }
                        projectCalls += 1
                        if (loaderKind === 'addDialog' && projectCalls === 1) {
                            return firstDeferred.promise
                        }
                        return [200, [scoutA, scoutB]]
                    },
                    '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => {
                        runsCalls += 1
                        if (loaderKind === 'latestRuns' && runsCalls === 1) {
                            return firstDeferred.promise
                        }
                        return [200, [makeRun({ skill_name: scoutA.skill_name })]]
                    },
                    '/api/projects/:team_id/signals/spaces/': () => [
                        200,
                        { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout', 1)] },
                    ],
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            mountedListLogic = spacesListLogic()
            mountedListLogic.mount()
            logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
            logic.mount()

            if (loaderKind === 'addDialog') {
                await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
                logic.actions.openAddDialog()
                logic.actions.closeAddDialog()
                logic.actions.openAddDialog()
                await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess'])
                await waitFor(() => {
                    expect(logic!.values.addDialogLoading).toBe(false)
                })
                expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual(['scout-2'])

                firstDeferred.resolve([500, { detail: 'Stale dialog error' }])
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.allProjectScoutsUnavailable).toBe(false)
                expect(logic.values.addDialogUnavailable).toBe(false)
                expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual(['scout-2'])
            } else if (loaderKind === 'scouts') {
                logic.actions.loadScouts()
                await expectLogic(logic).toDispatchActions(['loadScoutsSuccess'])
                expect(logic.values.sortedScouts.map((scout) => scout.id)).toEqual(['scout-1'])

                firstDeferred.resolve([500, { detail: 'Stale scouts error' }])
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.scoutsUnavailable).toBe(false)
                expect(logic.values.sortedScouts.map((scout) => scout.id)).toEqual(['scout-1'])
            } else {
                await expectLogic(logic).toDispatchActions(['loadScoutsSuccess'])
                logic.actions.loadLatestRuns()
                await expectLogic(logic).toDispatchActions(['loadLatestRunsSuccess'])
                expect(logic.values.rollups.get(scoutA.skill_name)?.latestRun?.run_id).toBe('run-1')

                firstDeferred.resolve([500, { detail: 'Stale runs error' }])
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.latestRunsFailed).toBe(false)
                expect(logic.values.runHistoryState).toBe('unknown')
                expect(logic.values.rollups.get(scoutA.skill_name)?.latestRun?.run_id).toBe('run-1')
            }
        }
    )

    it.each<[transition: 'gateOff' | 'teamChanged', completionKind: 'addSuccess' | 'detachSuccess' | 'detachNotFound']>(
        [
            ['gateOff', 'addSuccess'],
            ['gateOff', 'detachSuccess'],
            ['gateOff', 'detachNotFound'],
            ['teamChanged', 'addSuccess'],
            ['teamChanged', 'detachSuccess'],
            ['teamChanged', 'detachNotFound'],
        ]
    )(
        'skips refreshes, telemetry, and toasts when %s happens before %s completes',
        async (transition, completionKind) => {
            const scoutA = makeScout({ id: 'scout-1', display_name: 'Checkout Watch', space_id: SPACE_A_ID })
            const scoutB = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
            const writeDeferred = createDeferred<[number, SpaceApi | { detail: string } | null]>()
            let fleetConfigGets = 0
            let scopedConfigGets = 0
            let spacesListGets = 0

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                        const spaceId = new URL(request.url).searchParams.get('space_id')
                        if (spaceId === SPACE_A_ID) {
                            scopedConfigGets += 1
                            return [200, [scoutA]]
                        }
                        fleetConfigGets += 1
                        return [200, [scoutA, scoutB]]
                    },
                    '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                    '/api/projects/:team_id/signals/spaces/': () => {
                        spacesListGets += 1
                        return [
                            200,
                            { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout', 1)] },
                        ]
                    },
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                },
                post: {
                    '/api/projects/:team_id/signals/spaces/:id/scouts/': () => writeDeferred.promise,
                },
                delete: {
                    '/api/projects/:team_id/signals/spaces/:id/scouts/:scout_id/': () => writeDeferred.promise,
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            mountedFleetLogic = scoutFleetLogic()
            mountedFleetLogic.mount()
            mountedListLogic = spacesListLogic()
            mountedListLogic.mount()
            logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
            logic.mount()

            await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
            await expectLogic(mountedFleetLogic).toFinishAllListeners()
            await expectLogic(mountedListLogic).toFinishAllListeners()

            if (completionKind === 'addSuccess') {
                logic.actions.openAddDialog()
                await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
                await expectLogic(mountedListLogic).toFinishAllListeners()
                logic.actions.toggleScoutSelection('scout-2')
                logic.actions.submitAddScouts()
            } else {
                logic.actions.requestDetachScout(scoutA)
                logic.actions.confirmDetachScout()
            }

            captureSpy.mockClear()
            toastSuccessSpy.mockClear()
            toastErrorSpy.mockClear()

            if (transition === 'gateOff') {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            } else {
                const spacesGetsBeforeTeamSwitch = spacesListGets
                teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: MOCK_DEFAULT_TEAM.id + 1 })
                await waitFor(() => {
                    expect(spacesListGets).toBeGreaterThan(spacesGetsBeforeTeamSwitch)
                    expect(mountedListLogic!.values.spacesResponseLoading).toBe(false)
                })
            }

            const fleetGetsBeforeResolve = fleetConfigGets
            const scopedGetsBeforeResolve = scopedConfigGets
            const spacesGetsBeforeResolve = spacesListGets

            if (completionKind === 'addSuccess') {
                writeDeferred.resolve([200, makeSpace(SPACE_A_ID, 'Checkout', 2)])
                await expectLogic(logic).toDispatchActions(['addScoutsSucceeded']).toFinishAllListeners()
            } else if (completionKind === 'detachSuccess') {
                writeDeferred.resolve([204, null])
                await expectLogic(logic).toDispatchActions(['detachScoutSucceeded']).toFinishAllListeners()
            } else {
                writeDeferred.resolve([404, { detail: 'Scout is not in this space.' }])
                await expectLogic(logic).toDispatchActions(['detachScoutNotFound']).toFinishAllListeners()
            }
            await expectLogic(mountedFleetLogic).toFinishAllListeners()
            await expectLogic(mountedListLogic).toFinishAllListeners()

            expect(fleetConfigGets).toBe(fleetGetsBeforeResolve)
            expect(scopedConfigGets).toBe(scopedGetsBeforeResolve)
            expect(spacesListGets).toBe(spacesGetsBeforeResolve)
            const spaceTelemetryCalls = captureSpy.mock.calls.filter(
                ([eventName]) =>
                    Object.values(SPACE_SCOUTS_EVENTS).includes(eventName) ||
                    String(eventName).startsWith('Inbox space')
            )
            expect(spaceTelemetryCalls).toEqual([])
            expect(toastSuccessSpy).not.toHaveBeenCalled()
            expect(toastErrorSpy).not.toHaveBeenCalled()
        }
    )

    it.each([false, true])(
        'hides the first-report scout from space rows and Add scouts unless staff=%s',
        async (isStaff) => {
            userLogic.actions.loadUserSuccess({ ...MOCK_DEFAULT_USER, is_staff: isStaff })
            const regularInSpace = makeScout({ id: 'scout-1', display_name: 'Error Watch', space_id: SPACE_A_ID })
            const firstReportInSpace = makeScout({
                id: 'scout-first-in',
                skill_name: FIRST_REPORT_SCOUT_NAME,
                display_name: 'First Report',
                space_id: SPACE_A_ID,
            })
            const firstReportUnassigned = makeScout({
                id: 'scout-first-free',
                skill_name: FIRST_REPORT_SCOUT_NAME,
                display_name: 'First Report Free',
                space_id: null,
            })
            const regularUnassigned = makeScout({
                id: 'scout-2',
                display_name: 'Signup Watch',
                space_id: null,
            })

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                        const spaceId = new URL(request.url).searchParams.get('space_id')
                        return [
                            200,
                            spaceId === SPACE_A_ID
                                ? [regularInSpace, firstReportInSpace]
                                : [regularInSpace, firstReportUnassigned, regularUnassigned],
                        ]
                    },
                    '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                    '/api/projects/:team_id/signals/spaces/': () => [
                        200,
                        { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout', 1)] },
                    ],
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()

            expect(logic.values.sortedScouts.map((scout) => scout.id)).toEqual(
                isStaff ? ['scout-1', 'scout-first-in'] : ['scout-1']
            )

            logic.actions.openAddDialog()
            await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()

            expect(logic.values.addableScouts.unassigned.map((scout) => scout.id)).toEqual(
                isStaff ? ['scout-first-free', 'scout-2'] : ['scout-2']
            )
        }
    )

    it('shows a retryable refresh error instead of stale empty state when reload fails after a successful add', async () => {
        const addedScout = makeScout({ id: 'scout-2', display_name: 'Project Scout', space_id: null })
        let spaceGets = 0
        let failReload = true

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    if (spaceId === SPACE_A_ID) {
                        spaceGets += 1
                        if (spaceGets === 1) {
                            return [200, []]
                        }
                        return failReload
                            ? [500, { detail: 'Reload failed' }]
                            : [200, [{ ...addedScout, space_id: SPACE_A_ID }]]
                    }
                    return [200, [addedScout]]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout', 0)] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/': () => [200, makeSpace(SPACE_A_ID, 'Checkout', 1)],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <SpaceScoutsTab spaceId={SPACE_A_ID} />
            </TooltipProvider>
        )
        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
        expect(container.querySelector('[data-attr="inbox-space-scouts-empty"]')).not.toBeNull()

        logic.actions.openAddDialog()
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
        logic.actions.toggleScoutSelection('scout-2')
        logic.actions.submitAddScouts()
        await expectLogic(logic).toDispatchActions(['addScoutsSucceeded', 'loadScoutsFailure']).toFinishAllListeners()

        expect(container.querySelector('[data-attr="inbox-space-scouts-error"]')).not.toBeNull()
        expect(container.querySelector('[data-attr="inbox-space-scouts-empty"]')).toBeNull()

        failReload = false
        fireEvent.click(screen.getByText('Try again'))
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()

        expect(await screen.findByText('Project Scout')).toBeInTheDocument()
    })

    it.each<[string, boolean]>([
        ['a scout removed elsewhere disappears from the list', false],
        ['a deleted space transitions spaceLogic to missing', true],
    ])('handles detach 404 so %s', async (_label, spaceDeleted) => {
        const scoutA = makeScout({ id: 'scout-1', display_name: 'Checkout Watch', space_id: SPACE_A_ID })
        let initialLoad = true

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => {
                    if (initialLoad) {
                        initialLoad = false
                        return [200, [scoutA]]
                    }
                    return [200, []]
                },
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    {
                        count: spaceDeleted ? 0 : 1,
                        next: null,
                        previous: null,
                        results: spaceDeleted ? [] : [makeSpace(SPACE_A_ID, 'Checkout', 0)],
                    },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': () =>
                    spaceDeleted && !initialLoad
                        ? [404, { detail: 'Space not found.' }]
                        : [200, makeSpace(SPACE_A_ID, 'Checkout', initialLoad ? 1 : 0)],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/scouts/:scout_id/': () => [
                    404,
                    { detail: spaceDeleted ? 'Space not found.' : 'Scout is not in this space.' },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        mountedSpaceLogic = spaceLogic({ spaceId: SPACE_A_ID })
        mountedSpaceLogic.mount()
        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess']).toFinishAllListeners()
        await expectLogic(mountedSpaceLogic).toFinishAllListeners()

        logic.actions.requestDetachScout(scoutA)
        logic.actions.confirmDetachScout()
        await expectLogic(logic).toDispatchActions(['detachScoutNotFound', 'loadScoutsSuccess']).toFinishAllListeners()
        await expectLogic(mountedSpaceLogic).toFinishAllListeners()

        expect(logic.values.scoutPendingDetach).toBeNull()
        expect(logic.values.detachError).toBeNull()
        expect(logic.values.sortedScouts).toEqual([])
        expect(mountedSpaceLogic.values.spaceMissing).toBe(spaceDeleted)
    })

    it('renders run history from loaded runs only, says No recent runs only once fleet coverage is known, and shows refresh failures on cached rows', async () => {
        const neverRan = makeScout({
            id: 'scout-never',
            skill_name: 'signals-scout-never',
            display_name: 'Never Ran',
            last_run_at: null,
            space_id: SPACE_A_ID,
        })
        const ranOlder = makeScout({
            id: 'scout-older',
            skill_name: 'signals-scout-older',
            display_name: 'Older Run',
            last_run_at: '2026-10-01T09:00:00Z',
            space_id: SPACE_A_ID,
        })
        const schedulerTimestamp = dayjs().subtract(3, 'days').toISOString()
        const fetchedRunStartedAt = dayjs().subtract(2, 'hours').toISOString()
        const fetchedRunCompletedAt = dayjs().subtract(118, 'minutes').toISOString()
        const ranRecent = makeScout({
            id: 'scout-recent',
            skill_name: 'signals-scout-recent',
            display_name: 'Recent Run',
            last_run_at: schedulerTimestamp,
            space_id: SPACE_A_ID,
        })
        const runsDeferred = createDeferred<[number, SignalScoutRunSummaryApi[] | { detail: string }]>()
        let runsRequestCount = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => [200, [neverRan, ranOlder, ranRecent]],
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => {
                    runsRequestCount += 1
                    if (runsRequestCount === 1) {
                        return runsDeferred.promise
                    }
                    if (runsRequestCount === 2) {
                        return [
                            200,
                            [
                                makeRun({
                                    skill_name: ranRecent.skill_name,
                                    created_at: fetchedRunStartedAt,
                                    started_at: fetchedRunStartedAt,
                                    completed_at: fetchedRunCompletedAt,
                                }),
                            ],
                        ]
                    }
                    return [500, { detail: 'Runs refresh failed' }]
                },
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A_ID, 'Checkout', 3)] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <SpaceScoutsTab spaceId={SPACE_A_ID} />
            </TooltipProvider>
        )
        logic = spaceScoutsLogic({ spaceId: SPACE_A_ID })
        await expectLogic(logic).toDispatchActions(['loadScoutsSuccess'])
        await screen.findByText('Never Ran')

        // While runs are loading, no row falls back to last_run_at or claims "No runs yet".
        expect(logic.values.runHistoryState).toBe('loading')
        expect(screen.queryByText('No runs yet')).not.toBeInTheDocument()
        expect(screen.queryByText('No recent runs')).not.toBeInTheDocument()
        expect(screen.queryByText('Last run')).not.toBeInTheDocument()
        expect(screen.getAllByLabelText('Loading run history')).toHaveLength(3)

        // When the initial runs request fails, every row shows "History unavailable".
        runsDeferred.resolve([500, { detail: 'Runs unavailable' }])
        await expectLogic(logic).toDispatchActions(['loadLatestRunsFailure']).toFinishAllListeners()
        expect(logic.values.runHistoryState).toBe('unavailable')
        expect(screen.getAllByText('History unavailable')).toHaveLength(3)
        expect(screen.queryByText('Last run')).not.toBeInTheDocument()

        // Once runs load before the project fleet count is known, only scouts with a loaded run show "Last run";
        // scouts missing from the fleet read show nothing rather than claiming "No recent runs".
        logic.actions.loadLatestRuns()
        await expectLogic(logic).toDispatchActions(['loadLatestRunsSuccess']).toFinishAllListeners()
        expect(logic.values.runHistoryState).toBe('unknown')
        expect(screen.queryByText('No recent runs')).not.toBeInTheDocument()
        expect(screen.queryByText('No runs yet')).not.toBeInTheDocument()
        expect(screen.queryByText('History unavailable')).not.toBeInTheDocument()
        expect(screen.getAllByText('Last run')).toHaveLength(1)
        expect(screen.getByText('2 hours ago')).toBeInTheDocument()
        expect(screen.queryByText('3 days ago')).not.toBeInTheDocument()
        expect(screen.getByText('2 signals emitted')).toBeInTheDocument()
        const rowSeparators = Array.from(container.querySelectorAll('[data-attr="inbox-space-scout-row"] span')).filter(
            (el) => el.textContent === '·'
        )
        expect(rowSeparators).toHaveLength(0)

        // Once project scouts are loaded and fit inside the fleet coverage limit, scouts with no runs say "No recent runs".
        logic.actions.loadAllProjectScouts()
        await expectLogic(logic).toDispatchActions(['loadAllProjectScoutsSuccess']).toFinishAllListeners()
        expect(logic.values.runHistoryState).toBe('loaded')
        expect(screen.getAllByText('No recent runs')).toHaveLength(2)

        // When a subsequent runs refresh fails, rows without runs show "History unavailable" and the row with a cached run shows the refresh error.
        logic.actions.loadLatestRuns()
        await expectLogic(logic).toDispatchActions(['loadLatestRunsFailure']).toFinishAllListeners()
        expect(logic.values.latestRunsFailed).toBe(true)
        expect(screen.getAllByText('History unavailable')).toHaveLength(2)
        expect(screen.getByText('2 signals emitted')).toBeInTheDocument()
        expect(screen.getByText('Couldn’t refresh run history')).toBeInTheDocument()
    })
})
